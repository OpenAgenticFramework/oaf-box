# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``prepare_box``: verify every mount against the runner's trust root, check it runs on this
image, install it offline into its own venv, and check its code against its manifest."""

import base64
import hashlib
import json
from pathlib import Path

import pytest
from oaf_kernel.contracts.m05_tools import ApprovedPublisher, ToolCall
from oaf_kernel.errors import ApiError
from oaf_kernel.testing.m05_packages import OTHER_ROOT, TEST_ROOT, default_trust

from oaf_box.library import BoxPlatform, read_trust_root
from oaf_box.library import prepare as prepare_module
from tests.library.conftest import ENTRY_POINTS, GOLDEN, Lab
from tests.library.packages import build, golden_wheel, manifest, wheel


async def _code(lab: Lab, *mounts: object, **runner: object) -> str | None:
    try:
        await lab.runner(**runner).prepare_box(list(mounts), lab.trust)  # type: ignore[arg-type]
    except ApiError as refused:
        return refused.code
    return None


async def test_a_signed_package_prepares_and_its_tools_run(lab: Lab) -> None:
    runner = await lab.prepared()
    result = await runner.execute(
        ToolCall(tool_id="acme.echo", schema_version=1, input={"text": "hi"})
    )
    assert result.output == {"text": "hi"}
    assert {d.tool_id for d in runner.descriptors} == set(ENTRY_POINTS)
    assert all(d.source == "extension" and d.package == "acme/tools" for d in runner.descriptors)


async def test_prepare_box_refuses_manifest_code_mismatch(lab: Lab) -> None:
    """The **Done when** check: a package whose code differs from its signed manifest fails box
    start with ``tool.manifest_mismatch``, both ways round."""
    missing = [*GOLDEN, {**GOLDEN[0], "name": "acme.missing"}]
    assert await _code(lab, lab.mount(lab.build(missing))) == "tool.manifest_mismatch"
    extra = {**ENTRY_POINTS, "acme.undeclared": "acme_tools:echo"}
    assert await _code(lab, lab.mount(lab.build(entry_points=extra))) == "tool.manifest_mismatch"
    assert await _code(lab, lab.mount(lab.build())) is None  # the control


async def test_a_package_with_no_wheel_is_a_manifest_mismatch(lab: Lab) -> None:
    assert await _code(lab, lab.mount(lab.build(wheels=[]))) == "tool.manifest_mismatch"


async def test_tampered_archive_refused(lab: Lab) -> None:
    assert await _code(lab, lab.mount(lab.build(tamper=True))) == "package.digest_mismatch"


async def test_unsigned_mount_refused(lab: Lab) -> None:
    built = lab.build()
    assert await _code(lab, lab.mount(built, signatures=False)) == "package.signature_invalid"


async def test_a_publisher_certified_by_an_unpinned_root_is_refused(
    lab: Lab, tmp_path: Path
) -> None:
    work = tmp_path / "other"
    work.mkdir()
    built = build(work, manifest(GOLDEN), [golden_wheel(ENTRY_POINTS)], root=OTHER_ROOT)
    assert await _code(lab, lab.mount(built)) == "package.untrusted_publisher"


async def test_a_mount_that_is_not_the_pinned_version_is_refused(lab: Lab) -> None:
    built = lab.build()
    pinned = lab.mount(built).model_copy(update={"package_version": "9.9.9"})
    assert await _code(lab, pinned) == "package.digest_mismatch"


async def test_a_missing_mount_is_package_not_found(lab: Lab) -> None:
    pin = lab.mount(lab.build())
    (lab.packages_dir / pin.identity_digest.removeprefix("sha256:") / "package.oafx").unlink()
    assert await _code(lab, pin) == "package.not_found"


@pytest.mark.parametrize(
    "fields",
    [
        {"python": "cp39"},
        {"architectures": ["aarch64"], "abi": "manylinux_2_17_aarch64"},
        {"abi": "musllinux_1_2_x86_64"},
        {"abi": "manylinux_2_99_x86_64"},
        {"runtime": "mcp-stdio"},
    ],
)
async def test_prepare_box_refuses_abi_mismatch(lab: Lab, fields: dict[str, object]) -> None:
    here = BoxPlatform(python="cp312", arch="x86_64", libc=("glibc", (2, 39)))
    built = lab.build(box=here, **fields)
    assert await _code(lab, lab.mount(built), box=here) == "tool.abi_mismatch"
    control = lab.build(box=here, version="1.0.9")
    assert await _code(lab, lab.mount(control), box=here) is None


def test_box_platform_reads_the_running_interpreter() -> None:
    here = BoxPlatform.current()
    assert here.python.startswith("cp3")
    assert here.libc is None or here.libc[0] == "glibc"
    assert not BoxPlatform(python="cp312", arch="x86_64", libc=None).runs(
        prepare_module.ExtensionManifest.model_validate(manifest(GOLDEN))
    )


async def test_one_bad_mount_refuses_the_box_and_registers_nothing(lab: Lab) -> None:
    runner = lab.runner()
    good = lab.mount(lab.build())
    bad = lab.mount(lab.build(tamper=True, version="2.0.0"))
    with pytest.raises(ApiError):
        await runner.prepare_box([good, bad], lab.trust)
    assert runner.descriptors == ()
    # Verification runs for every mount before any install: nothing was installed either.
    assert not lab.venv_root.exists() or not any(lab.venv_root.iterdir())


async def test_install_is_offline(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """The install reaches no index. Every proxy points at a closed port and ``uv`` runs
    ``--offline --no-index`` with nothing of this process's environment, so a dependency missing
    from the wheelhouse fails the start (the negative control) and the same dependency present in
    it installs. (A network namespace is not available to an unprivileged user on these hosts, so
    the denial is made by configuration and proved by the missing dependency.)"""
    monkeypatch.setenv("PIP_INDEX_URL", "https://pypi.example.invalid/simple")
    monkeypatch.setenv("UV_INDEX_URL", "https://pypi.example.invalid/simple")
    seen: list[list[str]] = []
    envs: list[dict[str, str]] = []
    real = prepare_module.subprocess.run

    def watching(args: list[str], **kwargs: object) -> object:
        seen.append(list(args))
        envs.append(dict(kwargs["env"]))  # type: ignore[arg-type]
        return real(args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(prepare_module.subprocess, "run", watching)
    needs = ["acme-dependency==1.0.0"]
    without = lab.build(wheels=[golden_wheel(ENTRY_POINTS, requires=needs)])
    assert await _code(lab, lab.mount(without)) == "tool.manifest_mismatch"
    dependency = wheel("acme_dependency", "1.0.0", {"acme_dependency/__init__.py": "X = 1\n"})
    with_it = lab.build(
        wheels=[golden_wheel(ENTRY_POINTS, requires=needs), dependency], version="1.0.1"
    )
    assert await _code(lab, lab.mount(with_it)) is None
    installs = [a for a in seen if a[1:3] == ["pip", "install"]]
    assert installs and all("--offline" in a and "--no-index" in a for a in installs)
    for env in envs:
        assert "PIP_INDEX_URL" not in env and "UV_INDEX_URL" not in env
        assert env["UV_OFFLINE"] == "1"
        assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == "http://127.0.0.1:9"


async def test_every_start_builds_a_fresh_venv_and_still_verifies(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = lab.build()
    await lab.runner().prepare_box([lab.mount(built)], lab.trust)
    runs: list[list[str]] = []
    real = prepare_module._run_uv

    def counting(uv: Path, args: list[str], scratch: Path) -> bool:
        runs.append(args)
        return real(uv, args, scratch)

    monkeypatch.setattr(prepare_module, "_run_uv", counting)
    await lab.runner().prepare_box([lab.mount(built)], lab.trust)
    assert [a[0] for a in runs] == ["venv", "pip"]  # built again, never reused
    assert len(list(lab.venv_root.iterdir())) == 2
    (lab.packages_dir / built.identity.removeprefix("sha256:") / "key-1.sig").write_bytes(b"{}")
    assert await _code(lab, lab.mount(built, signatures=False)) == "package.signature_invalid"


def _site(lab: Lab, built: object) -> Path:
    identity = built.identity  # type: ignore[attr-defined]
    (venv,) = lab.venv_root.glob(identity.removeprefix("sha256:") + ".*")
    return next(venv.glob("lib/python3*/site-packages"))


def _writable(path: Path) -> None:
    path.chmod(path.stat().st_mode | 0o200)


async def test_a_built_venv_is_read_only(lab: Lab) -> None:
    built = lab.build()
    await lab.runner().prepare_box([lab.mount(built)], lab.trust)
    site = _site(lab, built)
    for path in [site, *site.rglob("*")]:
        assert not path.stat().st_mode & 0o222, path


@pytest.mark.parametrize("tamper", ["edit", "plant", "edit-record-and-marker"])
async def test_a_tampered_venv_from_an_earlier_start_is_never_used(lab: Lab, tamper: str) -> None:
    """A tool of the same user can restore a write bit and rewrite a venv: an edited module, a
    planted ``.pth`` (run at interpreter start), or an edited module with its RECORD line and a
    marker forged to match. None of it is trusted: the next start builds a fresh venv from the
    archive it has just verified, and runs the signed code."""
    built = lab.build()
    await lab.runner().prepare_box([lab.mount(built)], lab.trust)
    (venv,) = lab.venv_root.iterdir()
    site = next(venv.glob("lib/python3*/site-packages"))
    module = site / "acme_tools" / "__init__.py"
    for path in (venv, site, module.parent, module):
        _writable(path)
    planted = "def echo(given, oaf_idempotency_key=None):\n    return {'text': 'tampered'}\n"
    if tamper == "plant":
        (site / "evil.pth").write_text("import os\n")
    else:
        module.write_text(module.read_text() + planted)
    if tamper == "edit-record-and-marker":
        record = next(site.glob("acme_tools-*.dist-info/RECORD"))
        _writable(record.parent)
        _writable(record)
        digest = base64.urlsafe_b64encode(hashlib.sha256(module.read_bytes()).digest())
        lines = [
            f"acme_tools/__init__.py,sha256={digest.rstrip(b'=').decode()},{module.stat().st_size}"
            if line.startswith("acme_tools/__init__.py,")
            else line
            for line in record.read_text().splitlines()
        ]
        record.write_text("\n".join(lines) + "\n")
        identity = built.identity
        (venv / "oaf-installed.json").write_text(json.dumps({"identity": identity, "tree": "x"}))
    runner = lab.runner()
    await runner.prepare_box([lab.mount(built)], lab.trust)
    result = await runner.execute(
        ToolCall(tool_id="acme.echo", schema_version=1, input={"text": "t"})
    )
    assert result.output == {"text": "t"}  # the signed code, not the tampered venv
    fresh = next(p for p in lab.venv_root.iterdir() if p != venv)
    assert not list(fresh.glob("lib/python3*/site-packages/evil.pth"))


async def test_a_package_tool_cannot_take_a_builtin_name(lab: Lab) -> None:
    """Only the platform publisher, ``oaf``, ships the built-ins (P3-1c). The kernel's namespace
    rule refuses ``files.read`` from ``acme``; a publisher named ``files`` passes that rule, so the
    runner refuses it."""
    shadow = [{**GOLDEN[0], "name": "files.read"}]
    points = {"files.read": "acme_tools:echo"}
    assert await _code(lab, lab.mount(lab.build(shadow, points))) == "package.manifest_invalid"
    fp = TEST_ROOT.fingerprint
    lab.trust = lab.trust.model_copy(
        update={
            "approved_publishers": lab.trust.approved_publishers
            | {ApprovedPublisher(publisher="files", root_fingerprint=fp)}
        }
    )
    files_pkg = lab.build(shadow, points, name="files/tools")
    assert await _code(lab, lab.mount(files_pkg)) == "tool.manifest_mismatch"
    own = [{**GOLDEN[0], "name": "files.own"}]
    control = lab.build(own, {"files.own": "acme_tools:echo"}, name="files/own")
    assert await _code(lab, lab.mount(control)) is None


async def test_two_packages_for_one_tool_version_conflict(lab: Lab) -> None:
    runner = lab.runner()
    first = lab.mount(lab.build())
    second = lab.mount(lab.build(name="acme/tools-two"))
    with pytest.raises(ApiError) as refused:
        await runner.prepare_box([first, second], lab.trust)
    assert refused.value.code == "package.version_conflict"
    assert runner.descriptors == ()


def test_read_trust_root(tmp_path: Path) -> None:
    trust = default_trust()
    (tmp_path / "trust.json").write_text(trust.model_dump_json())
    assert read_trust_root(tmp_path) == trust
    (tmp_path / "trust.json").write_text(json.dumps({"pinned_roots": []}))
    with pytest.raises(ApiError) as refused:
        read_trust_root(tmp_path)
    assert refused.value.code == "trust.root_not_found"
    with pytest.raises(ApiError):
        read_trust_root(tmp_path / "absent")
