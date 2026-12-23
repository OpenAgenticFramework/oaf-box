# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The package as a whole: manifest, examples, signing, reproducibility, what its code may use."""

import ast
import io
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from jsonschema import Draft202012Validator
from oaf_kernel.contracts.m05_tools import BUILTIN_TOOL_IDS, PLATFORM_PUBLISHER, PackageMount
from oaf_kernel.errors import ApiError
from oaf_kernel.packages import identity_digest, parse_manifest

from oaf_box.builtin import _route, build
from oaf_box.library import BoxPlatform, BoxToolRunner, route_env_name
from oaf_box.library.routes import credential_free_route
from oaf_box.library.runner import (
    FREE_ROUTE_TOOLS,
    READ_MEMORY,
    READ_TEXT,
    SAVE_ARTIFACT,
    SAVE_MEMORY,
)
from tests.builtin import upstream
from tests.builtin.conftest import Box, fingerprint

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "examples"
SOURCE = REPO / "src" / "oaf_box" / "builtin"


def _manifest() -> dict[str, object]:
    return build.manifest(arch=BoxPlatform.current().arch)


def _tools() -> list[dict[str, object]]:
    tools = _manifest()["tools"]
    assert isinstance(tools, list)
    return tools


def test_the_manifest_is_the_platform_package_and_parses() -> None:
    parsed = parse_manifest(json.dumps(_manifest()).encode())
    assert parsed.name == "oaf/builtin" and parsed.publisher == PLATFORM_PUBLISHER
    assert {t.name for t in parsed.tools} == set(build.ENTRY_POINTS)


def test_no_builtin_package_tool_takes_a_static_builtin_name() -> None:
    """A registered schema version is immutable: the six slice tools keep their static
    descriptors, so the package must not declare any of them again."""
    assert not {t["name"] for t in _tools()} & set(BUILTIN_TOOL_IDS)


def test_every_tool_has_an_entry_point_in_its_family_module() -> None:
    for name, target in build.ENTRY_POINTS.items():
        module, _, function = target.partition(":")
        assert module in build.MODULES and name.split(".", 1)[0] in (module, "files")
        source = (SOURCE / f"{module}.py").read_text()
        assert f"def {function}(" in source, name


def test_write_act_builtins_declare_reconcile_or_are_marked_never_retried() -> None:
    """Every ``write_act`` tool either accepts an idempotency key **and** names a reconcile read
    tool of the package, or is ``http.request``, which the description marks as never retried
    automatically (M9 waits for a person, ADR 0013 gate g)."""
    tools = {t["name"]: t for t in _tools()}
    acting = [t for t in tools.values() if t["effect"] == "write_act"]
    assert {t["name"] for t in acting} == {
        "http.request",
        "email.send",
        "gmail.send",
        "calendar.create_event",
        "github.create_issue",
        "github.comment",
    }
    for tool in acting:
        if tool["name"] == "http.request":
            assert "reconcile_operation" not in tool and not tool.get("accepts_idempotency_key")
            assert "Never retried automatically" in str(tool["description"])
            continue
        assert tool.get("accepts_idempotency_key") is True, tool["name"]
        checker = tools[str(tool["reconcile_operation"])]
        assert checker["effect"] == "read" and checker.get("accepts_idempotency_key") is True
        # The checker runs on the acting tool's own input (ADR 0002 rule 8).
        example = json.loads((EXAMPLES / str(tool["name"]) / "example.json").read_text())
        assert Draft202012Validator(checker["input_schema"]).is_valid(example)


def test_every_tool_has_a_schema_valid_example() -> None:
    tools = {t["name"]: t for t in _tools()}
    assert {p.name for p in EXAMPLES.iterdir()} == set(tools)
    for name, tool in tools.items():
        examples = sorted((EXAMPLES / name).glob("*.json"))
        assert examples, name
        for path in examples:
            Draft202012Validator(tool["input_schema"]).validate(json.loads(path.read_text()))


async def test_every_builtin_example_is_schema_valid_and_runs_in_a_box(box: Box) -> None:
    """Each example, through ``BoxToolRunner.execute`` in the package's own venv, against its
    recorded upstream: an output that matches the output schema (the runner validates it), and
    for a reconcile tool, ``done``. The email tools reach the fake IMAP and SMTP servers with the
    injected connection; ``files.save_artifact`` stores through the agent's store."""
    tools = {t["name"]: t for t in _tools()}
    for name, tool in tools.items():
        for path in sorted((EXAMPLES / name).glob("*.json")):
            given = json.loads(path.read_text())
            key = upstream.KEY if tool.get("accepts_idempotency_key") else None
            before = _reached(box, name)
            result = await box.call(name, given, key)
            # It ran for real: the tool's own process reached the recorded upstream.
            assert _reached(box, name) > before, name
            assert result.error is None and result.output is not None, (name, result.error)
            Draft202012Validator(tool["output_schema"]).validate(result.output)
            if name in {
                "email.find_sent",
                "gmail.find_sent",
                "calendar.get_event",
                "github.find_by_marker",
            }:
                assert result.output["outcome"] == "done", name
            # Everything these tools return came from outside the tenant; a stored workspace
            # file's receipt did not.
            assert result.untrusted is (name not in {"files.save_artifact", "memory.save"}), name


def _reached(box: Box, name: str) -> int:
    if name.startswith("email."):
        return len(box.mail.routes.requests)
    if name == "files.save_artifact":
        return len(box.artifacts.saved)
    if name.startswith("memory."):
        return box.memory.calls
    if name == READ_TEXT:
        return box.files.calls
    return len(box.broker.seen)


def test_build_is_reproducible(tmp_path: Path) -> None:
    """Two builds of the same source are one identity: what is signed is what anyone can
    rebuild from the tag."""
    one = identity_digest(build.build_tree(tmp_path / "one"))
    two = identity_digest(build.build_tree(tmp_path / "two"))
    assert one == two
    other = identity_digest(build.build_tree(tmp_path / "three", version="9.9.9"))
    assert other != one


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.2.3", "1.2.3"),
        ("1.2.3-rc.1", "1.2.3rc1"),
        ("1.2.3-rc1", "1.2.3rc1"),
        ("1.2.3-alpha.2", "1.2.3a2"),
        ("1.2.3-beta.10", "1.2.3b10"),
    ],
)
def test_the_wheel_takes_the_pep_440_spelling_of_the_version(version: str, expected: str) -> None:
    name, blob = build.wheel(version)
    assert name == f"oaf_builtin-{expected}-py3-none-any.whl"
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        metadata = archive.read(f"oaf_builtin-{expected}.dist-info/METADATA").decode()
    assert f"Version: {expected}\n" in metadata


@pytest.mark.parametrize("version", ["1.2.3-dev.1", "1.2.3-rc.1.2", "1.2", "v1.2.3"])
def test_a_version_with_no_pep_440_spelling_is_refused(version: str) -> None:
    with pytest.raises(ValueError):
        build.wheel_version(version)


async def test_a_prerelease_package_installs_in_a_box(
    root: Ed25519PrivateKey, tmp_path: Path
) -> None:
    """The manifest keeps the tag's semantic version; the wheel inside installs offline."""
    arch = BoxPlatform.current().arch
    identity, _ = build.write_mount(tmp_path / "packages", root, arch=arch, version="1.2.3-rc.1")
    runner = BoxToolRunner(packages_dir=tmp_path / "packages", venv_root=tmp_path / "venvs")
    mount = PackageMount(
        package=build.PACKAGE_NAME,
        package_version="1.2.3-rc.1",
        identity_digest=identity,
        archive_object="obj_builtin_archive_rc",
        signature_objects=("obj_builtin_signature_rc",),
    )
    await runner.prepare_box([mount], build.platform_trust(fingerprint(root)))
    assert {d.package_version for d in runner.descriptors if d.package} == {"1.2.3-rc.1"}


def test_the_signed_package_verifies_against_its_root_only(
    root: Ed25519PrivateKey, tmp_path: Path
) -> None:
    identity, mount = build.write_mount(tmp_path / "packages", root)
    assert build.verify_mount(mount, build.platform_trust(fingerprint(root))) == identity
    other = Ed25519PrivateKey.generate()
    with pytest.raises(ApiError) as refused:
        build.verify_mount(mount, build.platform_trust(fingerprint(other)))
    assert refused.value.code == "package.untrusted_publisher"


def test_a_tampered_archive_is_refused(root: Ed25519PrivateKey, tmp_path: Path) -> None:
    _, mount = build.write_mount(tmp_path / "packages", root)
    _, other = build.write_mount(tmp_path / "others", root, version="9.9.9")
    # The archive of another version under this version's signature.
    (mount / "package.oafx").write_bytes((other / "package.oafx").read_bytes())
    with pytest.raises(ApiError) as refused:
        build.verify_mount(mount, build.platform_trust(fingerprint(root)))
    assert refused.value.code == "package.signature_invalid"


async def test_a_box_refuses_the_package_signed_by_another_root(
    mounted: tuple[Path, PackageMount], tmp_path: Path
) -> None:
    packages, mount = mounted
    runner = BoxToolRunner(packages_dir=packages, venv_root=tmp_path / "venvs")
    trust = build.platform_trust(fingerprint(Ed25519PrivateKey.generate()))
    with pytest.raises(ApiError) as refused:
        await runner.prepare_box([mount], trust)
    assert refused.value.code == "package.untrusted_publisher"


def test_sign_signs_only_the_platform_package(root: Ed25519PrivateKey) -> None:
    data = dict(_manifest(), name="acme/builtin")
    with pytest.raises(ValueError):
        build.sign("sha256:" + "0" * 64, data, root)


def test_release_reads_the_root_from_the_environment_only(
    root: Ed25519PrivateKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pinned = ["--root-fingerprint", fingerprint(root)]
    monkeypatch.delenv(build.ROOT_KEY_ENV, raising=False)
    assert build._main(["release", "--out", str(tmp_path / "none"), *pinned]) == 2
    assert not (tmp_path / "none").exists()
    monkeypatch.setenv(build.ROOT_KEY_ENV, _pem(root))
    out = tmp_path / "out"
    assert build._main(["release", "--out", str(out), *pinned]) == 0
    assert not [p for p in out.rglob("*") if p.is_file() and b"PRIVATE KEY" in p.read_bytes()]
    check = ["verify", "--dir", str(out), "--root-fingerprint", fingerprint(root)]
    assert build._main(check) == 0
    other = fingerprint(Ed25519PrivateKey.generate())
    with pytest.raises(ApiError):
        build._main(["verify", "--dir", str(out), "--root-fingerprint", other])


def _pem(key: Ed25519PrivateKey) -> str:
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


def test_release_refuses_a_root_that_is_not_the_pinned_one_and_writes_nothing(
    root: Ed25519PrivateKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A secret holding the wrong root (a test key, a rotated key) fails before anything is
    built, not later at the verify step or in the image."""
    monkeypatch.setenv(build.ROOT_KEY_ENV, _pem(root))
    refused = tmp_path / "refused"
    other = fingerprint(Ed25519PrivateKey.generate())
    assert build._main(["release", "--out", str(refused), "--root-fingerprint", other]) == 3
    assert not refused.exists()
    # The same call with the pinned fingerprint does write: the refusal above is the check's.
    signed = tmp_path / "signed"
    assert (
        build._main(["release", "--out", str(signed), "--root-fingerprint", fingerprint(root)]) == 0
    )
    assert [p.name for p in signed.iterdir()] != []


def test_release_has_no_default_fingerprint(
    root: Ed25519PrivateKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(build.ROOT_KEY_ENV, _pem(root))
    with pytest.raises(SystemExit) as stopped:
        build._main(["release", "--out", str(tmp_path / "out")])
    assert stopped.value.code == 2
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "value",
    [
        "not a key",
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        .decode(),
        Ed25519PrivateKey.generate()
        .private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"pw"))
        .decode(),
    ],
    ids=["garbage", "ec-key", "encrypted-ed25519"],
)
@pytest.mark.parametrize("command", ["release", "fingerprint"])
def test_a_root_that_is_not_an_ed25519_key_is_refused_without_echoing_it(
    value: str,
    command: str,
    root: Ed25519PrivateKey,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(build.ROOT_KEY_ENV, value)
    argv = [command]
    if command == "release":
        argv += ["--out", str(tmp_path / "out"), "--root-fingerprint", fingerprint(root)]
    assert build._main(argv) == 2
    said = capsys.readouterr()
    assert said.out == ""
    assert said.err == f"{build.ROOT_KEY_ENV} is not an Ed25519 private key in PEM\n"
    assert not (tmp_path / "out").exists()


def test_fingerprint_prints_the_roots_public_fingerprint_only(
    root: Ed25519PrivateKey, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(build.ROOT_KEY_ENV, _pem(root))
    assert build._main(["fingerprint"]) == 0
    said = capsys.readouterr()
    assert said.out == fingerprint(root) + "\n"
    assert said.err == ""
    monkeypatch.delenv(build.ROOT_KEY_ENV)
    assert build._main(["fingerprint"]) == 2
    said = capsys.readouterr()
    assert said.out == ""
    assert said.err == f"{build.ROOT_KEY_ENV} is not set\n"


def test_only_the_release_workflow_names_the_root_secret() -> None:
    """The root's secret is read in one place: release.yml's sign step. The pull-request image
    job makes its own throwaway root and must never reach for the real one."""
    uses = {
        path.name: path.read_text().count("secrets." + build.ROOT_KEY_ENV)
        for path in sorted((REPO / ".github" / "workflows").glob("*.y*ml"))
    }
    assert {name: n for name, n in uses.items() if n} == {"release.yml": 1}
    assert "image.yml" in uses


#: The two workflow images, and they are deliberately different packages. The release image
#: carries built-ins signed by the platform root every installation pins; the CI image
#: (oaf-box#34) carries a root that existed for the length of one job, so no installation can pin
#: it and nothing may deploy it -- it exists so oaf-runner's real-container tests have an image to
#: pull.
RELEASE_WORKFLOW_IMAGE = "ghcr.io/openagenticframework/oaf-workflow"
CI_WORKFLOW_IMAGE = "ghcr.io/openagenticframework/oaf-workflow-ci"


def _names_release_image(text: str) -> bool:
    """Does ``text`` name the release's workflow image *itself*? A plain ``in`` test is also
    satisfied by ``oaf-workflow-ci``, which is a different package."""
    return re.search(re.escape(RELEASE_WORKFLOW_IMAGE) + r"(?![\w.-])", text) is not None


def test_the_release_alone_publishes_the_signed_workflow_image() -> None:
    """oaf-box#35: the release image carries the signed built-ins, so only the release (which holds
    the root) builds it for the registry and pushes it by digest; no other workflow names it."""
    workflows = REPO / ".github" / "workflows"
    release = (workflows / "release.yml").read_text()
    assert f"WORKFLOW_IMAGE: {RELEASE_WORKFLOW_IMAGE}\n" in release
    assert "-f images/workflow/Dockerfile" in release
    assert '-t "$WORKFLOW_IMAGE:$VERSION"' in release
    assert 'push "$WORKFLOW_IMAGE"\n' in release
    assert "oaf-workflow.digest" in release
    # Tested before the push, as the image about to be published.
    assert release.index("OAF_WORKFLOW_IMAGE:") < release.index("name: push by digest")
    assert _names_release_image(release)
    for path in sorted(p for p in workflows.glob("*.y*ml") if p.name != "release.yml"):
        assert not _names_release_image(path.read_text()), path.name
    # Both halves of the matcher, so a passing run above means what it says: the release name
    # matches, and the CI name -- the one thing that would make a plain substring test lie -- does
    # not.
    assert not _names_release_image(CI_WORKFLOW_IMAGE)


def test_a_push_to_main_publishes_the_ci_workflow_image_and_nothing_else() -> None:
    """oaf-box#34: oaf-runner's real-container tests (`-m docker`) need an image to pull, and the
    release image cannot be built until a platform root exists. So image.yml pushes the workflow
    image it already builds under the throwaway root, by digest, under its own CI name, on a push
    to main only -- after `tests/image` has run against exactly that image. The box image is still
    never pushed, and the root secret is still named only by the release (checked by
    ``test_only_the_release_workflow_names_the_root_secret``)."""
    workflows = REPO / ".github" / "workflows"
    image = (workflows / "image.yml").read_text()
    # Every assertion below is made against the `box` job's own text. The `diagnostic` job above it
    # has a `PUSH` env, an `if: env.PUSH == 'true'` gate and a digest artifact of its own, so a
    # whole-file search answers about that job and would hold with this job's gate deleted.
    box = image.split("\n  box:\n", 1)[1]
    assert f"WORKFLOW_IMAGE: {CI_WORKFLOW_IMAGE}\n" in box
    # Built under the throwaway root of this run, as before: the fingerprint comes from the sign
    # step, never from a repository secret or variable.
    assert '--build-arg PLATFORM_ROOT_FINGERPRINT="$ROOT_FINGERPRINT"' in box
    assert "vars.OAF_PLATFORM_ROOT_FINGERPRINT" not in image
    # Tested before the push, and the push happens on a push to main only.
    assert box.index("-m image tests/image") < box.index("name: push the workflow image")
    pushed = box.index('docker push "$WORKFLOW_IMAGE')
    assert box.index("name: push the workflow image") < pushed
    # The gate is this step's own, between the step's name and its push, not an earlier job's.
    step = box.index("name: push the workflow image")
    assert "if: env.PUSH == 'true'" in box[step:pushed]
    assert "PUSH: ${{ github.event_name == 'push' }}" in box
    # The digest goes where oaf-runner can read it: the step summary and a named artifact. Checked
    # by what each one writes, because the file name alone also appears in the cleanup step's `rm`.
    assert '>> "$GITHUB_STEP_SUMMARY"' in box[pushed:]
    assert "name: oaf-workflow-ci-digest-${{ github.sha }}" in box
    assert "path: oaf-workflow-ci.digest" in box
    # The box image carries the built-ins too and is still release-only.
    assert "IMAGE: oaf-box-ci\n" in box
    assert 'docker push "$IMAGE' not in box
    # Every workflow but the release: the only pushes anywhere are image.yml's diagnostic image
    # and this CI workflow image.
    pushes = {}
    others = sorted(p for p in workflows.glob("*.y*ml") if p.name != "release.yml")
    assert "image.yml" in {p.name for p in others}
    for path in others:
        lines = [line.strip() for line in path.read_text().splitlines() if "docker push" in line]
        if lines:
            pushes[path.name] = lines
    assert pushes == {
        "image.yml": [
            'docker push "$IMAGE:${GITHUB_SHA}"',
            'docker push "$WORKFLOW_IMAGE:${GITHUB_SHA}"',
        ]
    }


def test_the_ci_workflow_image_names_the_commit_it_was_built_from() -> None:
    """oaf-runner pins oaf-workflow-ci by digest beside the oaf-box commit it came from, and its
    workflow-box-tests job refuses the pin unless the image's ``org.opencontainers.image.revision``
    label starts with that commit. An image built without the label reads as the empty string and
    can never be pinned, so the build labels it and a step refuses a missing or wrong label before
    the push."""
    image = (REPO / ".github" / "workflows" / "image.yml").read_text()
    box = image.split("\n  box:\n", 1)[1]
    build = box.index("-f images/workflow/Dockerfile")
    tagged = box.index('-t "$WORKFLOW_IMAGE:$TAG"', build)
    assert '--label org.opencontainers.image.revision="$GITHUB_SHA"' in box[build:tagged]
    assert (
        '--label org.opencontainers.image.source="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY"'
        in box[build:tagged]
    )
    check = box.index("name: the workflow image names the commit it was built from")
    assert check < box.index("name: push the workflow image")
    step = box[check : box.index("\n      - ", check + 1)]
    assert 'test "$rev" = "$GITHUB_SHA"' in step
    assert "[0-9a-f]{40}" in step
    # The check is not gated on a push: a pull request that breaks the label fails before merge.
    assert "if:" not in step


def _release_step(name: str) -> str:
    """The `run: |` body of release.yml's step called ``name``, dedented."""
    lines = (REPO / ".github" / "workflows" / "release.yml").read_text().splitlines()
    start = lines.index(f"      - name: {name}")
    run = next(i for i in range(start, len(lines)) if lines[i] == "        run: |")
    body = []
    for line in lines[run + 1 :]:
        if line.strip() and not line.startswith(" " * 10):
            break
        # A commented-out command must not count as one.
        if not line.strip().startswith("#"):
            body.append(line[10:])
    return "\n".join(body) + "\n"


def test_the_release_signs_and_verifies_the_assistant_package_beside_the_builtins() -> None:
    """oaf-orchestrator#6: oaf/assistant is a platform package like oaf/builtin, signed in the same
    step (the only one that sees the root), verified against the same fingerprint, and published
    as a signed mount. No image carries it: an installation stores it and the runner mounts it."""
    sign = _release_step("sign")
    # The root reaches the sign step's own env and nothing wider: not the job, not another step.
    lines = (REPO / ".github" / "workflows" / "release.yml").read_text().splitlines()
    secret = [i for i, ln in enumerate(lines) if "secrets.OAF_PLATFORM_ROOT_KEY" in ln]
    assert len(secret) == 1
    step = max(i for i in range(secret[0]) if lines[i].startswith("      - "))
    assert lines[step] == "      - name: sign"
    assert lines[secret[0]].startswith("          OAF_PLATFORM_ROOT_KEY:")
    assert "--package assistant" in sign
    assert sign.count('--root-fingerprint "$ROOT_FINGERPRINT"') == 2
    assert "--out dist/assistant" in sign
    verify = _release_step("verify")
    assert "verify --package assistant" in verify and "--dir dist/assistant" in verify
    release = (REPO / ".github" / "workflows" / "release.yml").read_text()
    assert "name: oaf-assistant-${{ steps.packages.outputs.assistant }}" in release
    assert "path: dist/assistant\n" in release
    for dockerfile in ("images/box/Dockerfile", "images/workflow/Dockerfile"):
        assert "assistant" not in (REPO / dockerfile).read_text().lower(), dockerfile


def _release_push_script() -> str:
    """The `run: |` body of release.yml's "push by digest" step, dedented."""
    lines = (REPO / ".github" / "workflows" / "release.yml").read_text().splitlines()
    start = lines.index("      - name: push by digest")
    run = next(i for i in range(start, len(lines)) if lines[i] == "        run: |")
    body = []
    for line in lines[run + 1 :]:
        if line.strip() and not line.startswith(" " * 10):
            break
        body.append(line[10:])
    return "\n".join(body) + "\n"


@pytest.mark.parametrize(
    ("fails_on", "inspect_says", "exits_ok"),
    [
        ("", "sha256:" + "a" * 64, True),
        ("oaf-box:", "sha256:" + "a" * 64, False),
        ("oaf-workflow:", "sha256:" + "a" * 64, False),
        ("", "not-a-digest", False),
    ],
)
def test_the_release_push_step_cannot_swallow_a_failed_push(
    tmp_path: Path, fails_on: str, inspect_says: str, exits_ok: bool
) -> None:
    """The step's own script, run with a docker that fails the push of one image, or answers no
    valid digest: the step fails and writes no digest file. With a docker that works, both digest
    files name what was pushed."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = push ]; then\n'
        f'  case "$2" in *{fails_on or "never-matches"}*) exit 1;; esac\n'
        "  exit 0\n"
        "fi\n"
        f'echo "$3@{inspect_says}"\n'
    )
    docker.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "VERSION": "1.2.3",
        "IMAGE": "ghcr.io/openagenticframework/oaf-box",
        "WORKFLOW_IMAGE": "ghcr.io/openagenticframework/oaf-workflow",
        "ROOT_FINGERPRINT": "sha256:" + "b" * 64,
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }
    done = subprocess.run(
        ["bash", "-c", _release_push_script()],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert (done.returncode == 0) is exits_ok, done.stderr
    written = (tmp_path / "oaf-workflow.digest").exists()
    assert written is exits_ok
    if exits_ok:
        assert (tmp_path / "oaf-workflow.digest").read_text() == (
            f"ghcr.io/openagenticframework/oaf-workflow@{inspect_says}\n"
        )
        assert (tmp_path / "oaf-box.digest").exists()
    else:
        assert not (tmp_path / "oaf-box.digest").exists()


def test_no_private_key_is_committed() -> None:
    marker = b"-----BEGIN " + b"PRIVATE KEY-----"
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True
    ).stdout.split(b"\0")
    for name in filter(None, tracked):
        path = REPO / name.decode()
        if path.is_file():
            assert marker not in path.read_bytes(), name


def test_the_package_code_imports_the_standard_library_only() -> None:
    """The wheelhouse holds one wheel and nothing else: a third-party import would fail in the
    box's fresh venv, and a platform import would pull the box's own code into a tool."""
    allowed = set(sys.stdlib_module_names)
    for module in build.MODULES:
        tree = ast.parse((SOURCE / f"{module}.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # a relative import stays inside the package
                    continue
                names = [(node.module or "").split(".")[0]]
            else:
                continue
            assert set(names) <= allowed, (module, names)


def test_the_tools_name_routes_as_the_library_does() -> None:
    for route in ("conn_1a2b.github_api", "free.example.com", "free.a-b.example.org"):
        assert _route.env_name(route) == route_env_name(route)
    assert credential_free_route("example.com") == _route.FREE_ROUTE_PREFIX + "example.com"
    # The tools the library gives credential-free routes are exactly the package's tools that
    # declare neither a connection kind nor hosts.
    free = {t["name"] for t in _tools() if "connection_kind" not in t and not t.get("hosts")}
    assert free - {SAVE_ARTIFACT, READ_MEMORY, SAVE_MEMORY, READ_TEXT} == set(FREE_ROUTE_TOOLS)
