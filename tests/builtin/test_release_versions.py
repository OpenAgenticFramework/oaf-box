# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Each platform package is released at its own manifest's version, and only at a version
``released.json`` records for exactly that content (oaf-box#110).

The defect: release.yml derived one version from the release tag and passed it to both packages
with ``--version``, while ``released.json`` -- the record that makes a package version name one
content -- keys on each manifest's version. The two packages are at different versions
(``oaf/builtin`` 0.1.3, ``oaf/assistant`` 0.11.0 when this was written), so every tag stamped at
least one of them with a version naming other content: ``v0.1.0`` shipped
``oaf/assistant 0.1.0`` carrying what the record holds as ``0.2.0``'s content, and an installation
stored it under that name.
"""

import copy
import json
import subprocess
import tarfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from oaf_box.builtin import build, released
from tests.builtin.conftest import fingerprint

REPO = Path(__file__).resolve().parents[2]
RELEASE_YML = REPO / ".github" / "workflows" / "release.yml"


def _pem(key: Ed25519PrivateKey) -> str:
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


def _shipped_manifest(out: Path) -> dict[str, object]:
    """The manifest inside the one signed archive ``release`` wrote under ``out``."""
    (mount,) = [p for p in out.iterdir() if p.is_dir()]
    with tarfile.open(mount / "package.oafx") as tar:
        member = tar.extractfile("oaf-extension.json")
        assert member is not None
        data: dict[str, object] = json.loads(member.read())
    return data


def _release(package: str, out: Path, root: Ed25519PrivateKey, *extra: str) -> int:
    return build._main(
        [
            "release",
            "--package",
            package,
            "--out",
            str(out),
            "--root-fingerprint",
            fingerprint(root),
            *extra,
        ]
    )


def test_each_package_ships_at_its_own_manifest_version_and_the_two_differ(
    root: Ed25519PrivateKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both packages released from one tree, as release.yml does: each archive's version is that
    package's own manifest version, which ``released.json`` records for exactly this content."""
    monkeypatch.setenv(build.ROOT_KEY_ENV, _pem(root))
    record = released.load()
    shipped = {}
    for package, spec in build.SPECS.items():
        out = tmp_path / package
        assert _release(package, out, root) == 0
        version = str(_shipped_manifest(out)["version"])
        assert version == released.version(spec)
        assert record[spec.name]["versions"][version] == released.content_digest(spec)
        shipped[package] = version
    # The state the defect needs. With both packages at one version a single tag would be right for
    # both, and this test could not tell the defect from its absence. If the two manifests are ever
    # bumped to the same version, keep this test meaningful with a synthetic pair instead.
    assert shipped["builtin"] != shipped["assistant"], shipped


def test_release_has_no_version_flag(
    root: Ed25519PrivateKey, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No flag can separate the version an installation stores from the one the record holds."""
    monkeypatch.setenv(build.ROOT_KEY_ENV, _pem(root))
    for package in build.SPECS:
        out = tmp_path / package
        with pytest.raises(SystemExit) as stopped:
            _release(package, out, root, "--version", "9.9.9")
        assert stopped.value.code == 2
        assert not out.exists()


def _without_current_version(spec: build.PackageSpec) -> dict[str, object]:
    record = copy.deepcopy(released.load())
    del record[spec.name]["versions"][released.version(spec)]
    return record


def _current_version_naming_other_content(spec: build.PackageSpec) -> dict[str, object]:
    record = copy.deepcopy(released.load())
    record[spec.name]["versions"][released.version(spec)] = "sha256:" + "e" * 64
    return record


@pytest.mark.parametrize("package", sorted(build.SPECS))
@pytest.mark.parametrize(
    "tamper", [_without_current_version, _current_version_naming_other_content]
)
def test_release_refuses_a_version_the_record_does_not_hold_for_this_content(
    package: str,
    tamper,  # type: ignore[no-untyped-def]
    root: Ed25519PrivateKey,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Signing is refused, before anything is written, unless the version about to be shipped is
    the one ``released.json`` records for this content."""
    monkeypatch.setenv(build.ROOT_KEY_ENV, _pem(root))
    spec = build.SPECS[package]
    record = tamper(spec)
    monkeypatch.setattr(released, "load", lambda path=released.RECORD: record)
    refused = tmp_path / "refused"
    assert _release(package, refused, root) == 4
    assert not refused.exists()
    assert f"{spec.name}@{released.version(spec)}" in capsys.readouterr().err
    # The control: the same call against the real record signs.
    monkeypatch.undo()
    monkeypatch.setenv(build.ROOT_KEY_ENV, _pem(root))
    signed = tmp_path / "signed"
    assert _release(package, signed, root) == 0
    assert [p for p in signed.iterdir() if p.is_dir()] != []


@pytest.mark.parametrize("package", sorted(build.SPECS))
def test_version_prints_the_packages_own_manifest_version(
    package: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What release.yml names each package's artifact with: needs no key, prints nothing else."""
    monkeypatch.delenv(build.ROOT_KEY_ENV, raising=False)
    assert build._main(["version", "--package", package]) == 0
    said = capsys.readouterr()
    assert said.out == released.version(build.SPECS[package]) + "\n"
    assert said.err == ""


def test_version_refuses_a_version_the_record_does_not_hold(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = build.SPECS["assistant"]
    record = _without_current_version(spec)
    monkeypatch.setattr(released, "load", lambda path=released.RECORD: record)
    assert build._main(["version", "--package", "assistant"]) == 4
    said = capsys.readouterr()
    assert said.out == ""
    assert f"{spec.name}@{released.version(spec)}" in said.err


# ------------------------------------------------------------------------- release.yml itself


def _step(name: str) -> str:
    """The `run: |` body of release.yml's step called ``name``, dedented, comments dropped."""
    lines = RELEASE_YML.read_text().splitlines()
    start = lines.index(f"      - name: {name}")
    run = next(i for i in range(start, len(lines)) if lines[i] == "        run: |")
    body = []
    for line in lines[run + 1 :]:
        if line.strip() and not line.startswith(" " * 10):
            break
        if not line.strip().startswith("#"):
            body.append(line[10:])
    return "\n".join(body) + "\n"


def test_the_workflow_passes_no_version_to_either_package() -> None:
    release = RELEASE_YML.read_text()
    assert "--version" not in release
    sign = _step("sign")
    assert sign.count("oaf_box.builtin.build release") == 2
    assert (
        "VERSION:"
        not in release[release.index("      - name: sign") : release.index("      - name: verify")]
    )


def test_the_workflow_names_each_packages_artifact_with_its_own_version() -> None:
    """Each package's version is read from its own manifest, after the record agrees with it, and
    names that package's artifact; the release tag names the images and their digests only."""
    packages = _step("package versions")
    assert "oaf_box.builtin.build version --package builtin" in packages
    assert "oaf_box.builtin.build version --package assistant" in packages
    release = RELEASE_YML.read_text()
    # Read once the project is installed, before anything is signed.
    assert (
        release.index("run: uv sync --frozen --no-dev")
        < release.index("      - name: package versions")
        < release.index("      - name: sign")
    )
    assert "name: oaf-builtin-${{ steps.packages.outputs.builtin }}" in release
    assert "name: oaf-assistant-${{ steps.packages.outputs.assistant }}" in release
    assert "name: oaf-builtin-${{ steps.version.outputs.version }}" not in release
    assert "name: oaf-assistant-${{ steps.version.outputs.version }}" not in release


@pytest.mark.parametrize("refuses", ["", "builtin", "assistant"])
def test_the_package_versions_step_stops_when_the_record_refuses(
    tmp_path: Path, refuses: str
) -> None:
    """The step's own script, with a `uv` standing in for the build: when either package's version
    is refused, the step fails and writes no output, so nothing downstream gets a version."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        "for last; do :; done\n"
        f'if [ "$last" = "{refuses or "never-matches"}" ]; then echo refused >&2; exit 4; fi\n'
        'case "$last" in builtin) echo 0.1.3;; assistant) echo 0.11.0;; esac\n'
    )
    uv.chmod(0o755)
    out = tmp_path / "out"
    done = subprocess.run(
        ["bash", "-c", _step("package versions")],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "GITHUB_OUTPUT": str(out), "TAG": "v9.9.9"},
        capture_output=True,
        text=True,
    )
    if refuses:
        assert done.returncode == 4, done.stderr
        assert not out.exists() or "assistant=" not in out.read_text()
    else:
        assert done.returncode == 0, done.stderr
        assert out.read_text() == "builtin=0.1.3\nassistant=0.11.0\n"
