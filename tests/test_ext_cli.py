# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``oaf-ext``: a third-party package packed and signed with the CLI installs and runs, with no
change to platform code; packing is reproducible.

Every key here is made by ``oaf-ext root-init`` inside the test's own directory and thrown away
with it: the platform root is never used."""

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from oaf_kernel.context import Actor, TenantContext
from oaf_kernel.contracts.m05_tools import (
    ApprovedPublisher,
    ToolCall,
    ToolQuery,
    ToolRef,
    TrustRoot,
)
from oaf_kernel.errors import ApiError
from oaf_kernel.fakes.clock import FakeClock
from oaf_kernel.fakes.m05_tools import FakeTools
from oaf_kernel.packages import identity_digest, safe_extract, verify_package
from oaf_kernel.packages.manifest import MANIFEST_FILE
from oaf_kernel.packages.verify import parse_envelope
from oaf_kernel.pagination import PageParams
from pydantic import SecretStr

from oaf_box import ext_cli
from oaf_box.library import BoxToolRunner
from oaf_box.library.prepare import mount_dir
from tests.library.packages import golden_wheel, manifest, tool

PUBLISHER = "acme"


def _ctx(tenant: str, actor_id: str) -> TenantContext:
    return TenantContext(
        tenant_id=tenant,
        actor=Actor(kind="user", id=actor_id),
        credential="session",
        credential_hash=SecretStr("hash-planted"),
        source="ui",
        request_id="req_ext_cli",
    )


def _tree(directory: Path, *, reverse: bool = False) -> Path:
    """A sample third-party package tree: the manifest and one real wheel. ``reverse`` writes
    the files in the other order with other times, which must change nothing."""
    data = manifest([tool("acme.echo")], name=f"{PUBLISHER}/echo")
    name, blob = golden_wheel({"acme.echo": "acme_tools:echo"})
    files = [
        (MANIFEST_FILE, json.dumps(data, indent=2, sort_keys=True).encode() + b"\n"),
        (f"wheels/{name}", blob),
    ]
    for offset, (path, content) in enumerate(reversed(files) if reverse else files):
        target = directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        os.utime(target, (1_000_000 + offset * 977, 1_000_000 + offset * 977))
    return directory


def test_ext_cli_pack_is_reproducible(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Two packs of the same package, written in a different order at different times, are one
    identity and the same archive bytes."""
    first, second = _tree(tmp_path / "a" / "echo"), _tree(tmp_path / "b" / "echo", reverse=True)
    assert ext_cli.main(["pack", str(first), "--out", str(tmp_path / "1.oafx")]) == 0
    assert ext_cli.main(["pack", str(second), "--out", str(tmp_path / "2.oafx")]) == 0
    printed = [line.split()[0] for line in capsys.readouterr().out.splitlines()]
    assert printed[0] == printed[1] == identity_digest(first)
    assert (tmp_path / "1.oafx").read_bytes() == (tmp_path / "2.oafx").read_bytes()


async def test_package_added_without_core_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``root-init``, ``pack`` and ``sign`` make a package that installs through M05's install
    operation (the kernel's fake, which runs the one verifier), appears in ``find_tools``, and
    runs in a box, with its root pinned and its publisher approved: nothing else is changed."""
    keys = tmp_path / "keys"
    assert ext_cli.main(["root-init", "--publisher", PUBLISHER, "--out", str(keys)]) == 0
    root_fp = capsys.readouterr().out.split()[1]
    for private in ("root.key", "publisher.key"):
        assert stat.S_IMODE((keys / private).stat().st_mode) == 0o600
    assert root_fp.startswith("sha256:")

    archive = tmp_path / "out" / "acme-echo-1.0.0.oafx"
    assert ext_cli.main(["pack", str(_tree(tmp_path / "echo")), "--out", str(archive)]) == 0
    identity = capsys.readouterr().out.split()[0]
    sign_args = ["--key", str(keys / "publisher.key"), "--cert", str(keys / "acme-1.cert")]
    assert ext_cli.main(["sign", *sign_args, str(archive)]) == 0
    assert capsys.readouterr().out.strip() == identity
    signature = (archive.parent / "acme-1.sig").read_bytes()
    certificate = (archive.parent / "acme-1.cert").read_bytes()
    assert parse_envelope(signature).signatures[0][0] == "acme-1"

    # Install the platform's way: the operator pins the root and approves the publisher.
    catalogue = FakeTools(clock=FakeClock(datetime.now(UTC)))
    operator = _ctx("installation", "usr_operator")
    catalogue.add_operator(operator.actor.id)
    approval = ApprovedPublisher(publisher=PUBLISHER, root_fingerprint=root_fp)
    catalogue.set_trust([root_fp], [approval])
    await catalogue.install_package(operator, archive, [signature], [certificate])
    found = await catalogue.find_tools(
        _ctx("t1", "usr_builder"), ToolQuery(source="extension"), PageParams()
    )
    assert "acme.echo" in {d.tool_id for d in found.items}

    # And it runs in a box, verified against the same trust.
    packages = tmp_path / "packages"
    directory = mount_dir(packages, identity)
    directory.mkdir(parents=True)
    (directory / "package.oafx").write_bytes(archive.read_bytes())
    (directory / "acme-1.sig").write_bytes(signature)
    (directory / "acme-1.cert").write_bytes(certificate)
    mounts = await catalogue.package_mounts(
        _ctx("t1", "run_1").model_copy(update={"credential": "run"}),
        await catalogue.pin_tools(
            _ctx("t1", "usr_builder"), [ToolRef(tool_id="acme.echo", schema_version=1)]
        ),
    )
    runner = BoxToolRunner(packages_dir=packages, venv_root=tmp_path / "venvs")
    await runner.prepare_box(mounts, await catalogue.get_trust_policy())
    result = await runner.execute(
        ToolCall(tool_id="acme.echo", schema_version=1, input={"text": "hi"})
    )
    assert result.error is None and result.output is not None and "hi" in json.dumps(result.output)


def test_another_root_or_publisher_is_refused(tmp_path: Path) -> None:
    """The trust is the root's and the publisher's: a package signed with a key another root
    certifies, or for another publisher, does not verify, and sign refuses a key that is not the
    certificate's."""
    ext_cli.root_init(tmp_path / "a", PUBLISHER)
    ext_cli.root_init(tmp_path / "b", PUBLISHER)
    archive = tmp_path / "pkg.oafx"
    ext_cli.pack(_tree(tmp_path / "echo"), archive)
    with pytest.raises(ext_cli.CliError, match="not the one the certificate certifies"):
        ext_cli.sign(tmp_path / "a" / "publisher.key", tmp_path / "b" / "acme-1.cert", archive)
    ext_cli.root_init(tmp_path / "c", "other")
    with pytest.raises(ext_cli.CliError, match="not under the certificate's publisher"):
        ext_cli.sign(tmp_path / "c" / "publisher.key", tmp_path / "c" / "other-1.cert", archive)


def test_root_init_refuses_the_platform_publisher_and_never_overwrites(tmp_path: Path) -> None:
    with pytest.raises(ext_cli.CliError, match="platform publisher"):
        ext_cli.root_init(tmp_path / "x", "oaf")
    ext_cli.root_init(tmp_path / "k", PUBLISHER)
    before = (tmp_path / "k" / "root.key").read_bytes()
    with pytest.raises(ext_cli.CliError, match="already holds"):
        ext_cli.root_init(tmp_path / "k", PUBLISHER)
    assert (tmp_path / "k" / "root.key").read_bytes() == before


def test_no_command_prints_a_private_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = tmp_path / "keys"
    ext_cli.main(["root-init", "--publisher", PUBLISHER, "--out", str(keys)])
    archive = tmp_path / "pkg.oafx"
    ext_cli.main(["pack", str(_tree(tmp_path / "echo")), "--out", str(archive)])
    ext_cli.main(
        [
            "sign",
            "--key",
            str(keys / "publisher.key"),
            "--cert",
            str(keys / "acme-1.cert"),
            str(archive),
        ]
    )
    (keys / "broken.key").write_text("broken\nnot-an-ed25519-key-at-all\n")
    assert (
        ext_cli.main(
            [
                "sign",
                "--key",
                str(keys / "broken.key"),
                "--cert",
                str(keys / "acme-1.cert"),
                str(archive),
            ]
        )
        == 2
    )
    printed = capsys.readouterr()
    for private in ("root.key", "publisher.key", "broken.key"):
        body = (keys / private).read_text().splitlines()[1]
        assert body not in printed.out + printed.err


def test_a_trust_root_without_the_publisher_refuses_the_package(tmp_path: Path) -> None:
    """Pinning the root is not enough: the operator must approve the publisher for it (R15)."""
    fingerprint = ext_cli.root_init(tmp_path / "keys", PUBLISHER)
    archive = tmp_path / "out" / "pkg.oafx"
    identity = ext_cli.pack(_tree(tmp_path / "echo"), archive)
    ext_cli.sign(tmp_path / "keys" / "publisher.key", tmp_path / "keys" / "acme-1.cert", archive)
    tree = safe_extract(archive, tmp_path / "x")
    with pytest.raises(ApiError) as refused:
        verify_package(
            tree,
            [(archive.parent / "acme-1.sig").read_bytes()],
            [(archive.parent / "acme-1.cert").read_bytes()],
            TrustRoot(pinned_roots=frozenset({fingerprint}), approved_publishers=frozenset()),
        )
    assert refused.value.code == "package.untrusted_publisher"
    assert identity.startswith("sha256:")
