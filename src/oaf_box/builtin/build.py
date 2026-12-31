# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Pack, sign and verify the platform packages ``oaf/builtin`` and ``oaf/assistant`` (ADR 0002
rules 1-3 and 9).

Every function takes ``spec`` (``BUILTIN`` by default, or ``ASSISTANT``, the meta assistant's tools
of ``oaf_box.assistant_tools``, phase 3 Task 8a): which source directory, wheel name, modules and
entry points make the package. Both are signed the same way by the same root.

* ``build_tree(out, arch=..., version=...)`` writes the package tree: ``oaf-extension.json`` (this
  directory's manifest, with the version and the box architecture filled in) and ``wheels/`` with
  one pure-Python wheel of the family modules, built in memory with fixed times and order. The
  same source gives the same identity digest every time (``test_build_is_reproducible``).
* ``pack(tree, archive)`` writes the ``.oafx`` archive deterministically.
* ``sign(identity, manifest, root)`` makes the detached signature and its certificate: a fresh
  publisher key for ``oaf``, certified by the platform **root**, signs the identity, and is then
  thrown away. Only the root is long-lived, and only the release workflow holds it (repository
  secret ``OAF_PLATFORM_ROOT_KEY``, an Ed25519 private key in PEM, read from the environment and
  never written to a file). Each release's key id is ``oaf-<version>-<arch>``, so one release can
  be revoked by the root's revocation list without touching another.
* ``write_mount(out, ...)`` lays the result out as the runner mounts a package
  (``<out>/<64 hex>/package.oafx``, ``*.sig``, ``*.cert``), and ``verify_mount`` checks it with the
  kernel's one verifier against a trust root pinning the given root fingerprint.

No test key is a release key: tests and the pull-request image job generate their own root, and
nothing here has a default key or a default fingerprint. Commands:

* ``release --out <dir> --root-fingerprint sha256:<hex>`` (the release workflow): refuses before
  writing anything when ``OAF_PLATFORM_ROOT_KEY`` is unset, is not an Ed25519 key, or is not the
  root the fingerprint names, so a wrong secret cannot produce a package the image would refuse.
  The package is released at **its own manifest's version** and at no other: the command takes no
  version, and it refuses (exit 4, nothing written) unless ``released.json`` records that version
  for exactly this content (``released.check``). So the version an installation stores is always
  the one the record holds for what it stores (oaf-box#110: one release tag used to stamp both
  packages, which are at different versions).
* ``version --package <name>``: prints the package's manifest version, under the same check (exit
  4 when the record disagrees). The release workflow names each package's artifact with it.
* ``fingerprint``: prints the public fingerprint of the root in ``OAF_PLATFORM_ROOT_KEY``, the
  value maintainers store as ``OAF_PLATFORM_ROOT_FINGERPRINT`` (and the glue ``release.yaml``
  ships). It prints nothing secret.
* ``verify --dir <dir> --root-fingerprint sha256:<hex>`` (the image build).
"""

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_private_key,
)
from oaf_kernel.contracts.m05_tools import PLATFORM_PUBLISHER, ApprovedPublisher, TrustRoot
from oaf_kernel.packages import identity_digest, parse_manifest, safe_extract, verify_package
from oaf_kernel.packages.manifest import MANIFEST_FILE
from oaf_kernel.packages.verify import (
    CERTIFICATE_PAYLOAD_TYPE,
    PACKAGE_PAYLOAD_TYPE,
    certificate_payload,
    envelope_bytes,
    identity_payload,
    pae,
    root_fingerprint,
)

__all__ = [
    "DIST_NAME",
    "ENTRY_POINTS",
    "MODULES",
    "PACKAGE_NAME",
    "ROOT_KEY_ENV",
    "ASSISTANT",
    "BUILTIN",
    "SPECS",
    "PackageSpec",
    "Signed",
    "build_tree",
    "load_root_key",
    "manifest",
    "pack",
    "platform_trust",
    "sign",
    "verify_mount",
    "wheel",
    "wheel_version",
    "write_mount",
]

PACKAGE_NAME = f"{PLATFORM_PUBLISHER}/builtin"
#: The wheel's distribution and top-level import name.
DIST_NAME = "oaf_builtin"
#: The release workflow's secret: the platform root's Ed25519 private key, PEM.
ROOT_KEY_ENV = "OAF_PLATFORM_ROOT_KEY"
#: The modules of this directory that make up the wheel, in the order they are written.
MODULES = (
    "__init__",
    "_route",
    "http",
    "web",
    "rss",
    "email",
    "gmail",
    "calendar",
    "github",
    "files",
    "memory",
    "serpapi",
    "yt2txt",
)
#: Each tool's entry point, ``<module>:<function>`` under ``oaf_builtin``.
ENTRY_POINTS: Mapping[str, str] = {
    "http.get": "http:get",
    "http.request": "http:request",
    "web.fetch": "web:fetch",
    "rss.read": "rss:read",
    "email.read": "email:read",
    "email.send": "email:send_message",
    "email.find_sent": "email:find_sent",
    "gmail.search": "gmail:search",
    "gmail.read": "gmail:read",
    "gmail.send": "gmail:send_message",
    "gmail.find_sent": "gmail:find_sent",
    "calendar.list_events": "calendar:list_events",
    "calendar.create_event": "calendar:create_event",
    "calendar.get_event": "calendar:get_event",
    "github.get_issue": "github:get_issue",
    "github.list_issues": "github:list_issues",
    "github.create_issue": "github:create_issue",
    "github.comment": "github:comment",
    "github.find_by_marker": "github:find_by_marker",
    "files.save_artifact": "files:save_artifact",
    "files.read_text": "files:read_text",
    "memory.read": "memory:read",
    "memory.save": "memory:save",
    "serpapi.search": "serpapi:search",
    "yt2txt.transcribe": "yt2txt:transcribe",
    "yt2txt.get_transcript": "yt2txt:get_transcript",
}


@dataclass(frozen=True)
class PackageSpec:
    """One platform package: its name, the source package of its modules, the wheel's
    distribution name, the modules in write order and each tool's entry point."""

    name: str
    source: str
    dist: str
    modules: tuple[str, ...]
    entry_points: Mapping[str, str]
    summary: str


BUILTIN = PackageSpec(
    PACKAGE_NAME,
    "oaf_box.builtin",
    DIST_NAME,
    MODULES,
    ENTRY_POINTS,
    "The OpenAgenticFramework built-in tools",
)
#: The meta assistant's tools (M15 section 3). Their entry points name the modules' functions;
#: the box runs them in the agent's process (``oaf_box.assistant_tools.executor``).
ASSISTANT = PackageSpec(
    f"{PLATFORM_PUBLISHER}/assistant",
    "oaf_box.assistant_tools",
    "oaf_assistant",
    (
        "__init__",
        "_api",
        "record",
        "agents",
        "tools",
        "connections",
        "runs",
        "onboarding",
        "workflows",
        "apis",
        "models",
    ),
    {
        "agents.list": "agents:list_agents",
        "agents.get": "agents:get",
        "agents.create": "agents:create",
        "agents.update_draft": "agents:update_draft",
        "agents.add_tool": "agents:add_tool",
        "agents.remove_tool": "agents:remove_tool",
        "agents.lock": "agents:lock",
        "agents.request_test_run": "agents:request_test_run",
        "agents.request_publish": "agents:request_publish",
        "tools.find": "tools:find",
        "tools.describe": "tools:describe",
        "connections.list": "connections:list_connections",
        "connections.request_setup": "connections:request_setup",
        "runs.get": "runs:get",
        "runs.events": "runs:events",
        "onboarding.ask": "onboarding:ask",
        "onboarding.save_profile": "onboarding:save_profile",
        "workflows.create": "workflows:create",
        "workflows.get": "workflows:get",
        "workflows.add_node": "workflows:add_node",
        "workflows.remove_node": "workflows:remove_node",
        "workflows.update_node": "workflows:update_node",
        "workflows.connect_nodes": "workflows:connect_nodes",
        "workflows.disconnect": "workflows:disconnect",
        "workflows.set_mapping": "workflows:set_mapping",
        "workflows.check_expression": "workflows:check_expression",
        "node_kinds.list": "workflows:list_node_kinds",
        "recipes.find": "workflows:find_recipes",
        "workflows.lock": "workflows:lock",
        "workflows.request_test_run": "workflows:request_test_run",
        "workflows.request_publish": "workflows:request_publish",
        "workflows.request_triggers": "workflows:request_triggers",
        "apis.describe": "apis:describe",
        "apis.request_add": "apis:request_add",
        "providers.list_models": "models:list_models",
    },
    "The OpenAgenticFramework meta assistant's platform tools",
)
SPECS: Mapping[str, PackageSpec] = {"builtin": BUILTIN, "assistant": ASSISTANT}

#: A release's certificate is valid this long from signing: every box start re-verifies it.
CERTIFICATE_DAYS = 3650
_EPOCH = (2026, 1, 1, 0, 0, 0)
_ARCHES = ("x86_64", "aarch64")


def _source(name: str, spec: "PackageSpec | None" = None) -> bytes:
    return files((spec or BUILTIN).source).joinpath(name).read_bytes()


def manifest(
    *, arch: str = "x86_64", version: str | None = None, spec: "PackageSpec | None" = None
) -> dict[str, Any]:
    """The package manifest for ``arch``: this directory's ``oaf-extension.json`` with the
    architecture, its ABI tag and (when given) the version filled in. Checked by the kernel's
    manifest parser before it is returned."""
    if arch not in _ARCHES:
        raise ValueError("an architecture the manifest knows")
    spec = spec or BUILTIN
    data: dict[str, Any] = json.loads(_source(MANIFEST_FILE, spec))
    if data.get("name") != spec.name:
        raise ValueError("the manifest is not this package's")
    data["architectures"] = [arch]
    data["abi"] = f"manylinux_2_17_{arch}"
    if version is not None:
        data["version"] = version
    parse_manifest(json.dumps(data).encode())
    return data


def _record_hash(data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"sha256={digest}"


_PRERELEASE = re.compile(r"^(alpha|a|beta|b|rc|c|pre|preview)\.?(0|[1-9]\d*)$")
_PEP440_PRE = {"alpha": "a", "a": "a", "beta": "b", "b": "b"}


def wheel_version(version: str) -> str:
    """The PEP 440 spelling of a package version, for the wheel: the manifest's version is
    semantic versioning (``1.2.3-rc.1``), which an installer refuses in a wheel's name, so a
    pre-release becomes ``1.2.3rc1`` (``alpha``/``a``, ``beta``/``b``, ``rc``/``c``/``pre``/
    ``preview``). Any other pre-release is ``ValueError``: refused at build, never guessed."""
    core, _, pre = version.partition("-")
    if re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", core) is None:
        raise ValueError("a version is MAJOR.MINOR.PATCH")
    if not pre:
        return core
    match = _PRERELEASE.fullmatch(pre.lower())
    if match is None:
        raise ValueError("a pre-release is alpha, beta or rc and a number")
    return f"{core}{_PEP440_PRE.get(match.group(1), 'rc')}{match.group(2)}"


def wheel(version: str, spec: "PackageSpec | None" = None) -> tuple[str, bytes]:
    """``oaf_builtin-<PEP 440 version>-py3-none-any.whl``: the family modules and the entry
    points, built in memory with fixed times, modes and order (no build backend, no network)."""
    spec = spec or BUILTIN
    dist = spec.dist
    version = wheel_version(version)
    info = f"{dist}-{version}.dist-info"
    contents: dict[str, bytes] = {
        f"{dist}/{module}.py": _source(f"{module}.py", spec) for module in spec.modules
    }
    contents[f"{info}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n"
        f"Summary: {spec.summary}\nLicense: Apache-2.0\n"
    ).encode()
    contents[f"{info}/WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: oaf-box\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    lines = "".join(f"{name} = {dist}.{target}\n" for name, target in spec.entry_points.items())
    contents[f"{info}/entry_points.txt"] = f"[oaf.tools]\n{lines}".encode()
    record = [f"{path},{_record_hash(data)},{len(data)}" for path, data in contents.items()]
    record.append(f"{info}/RECORD,,")
    contents[f"{info}/RECORD"] = ("\n".join(record) + "\n").encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in contents.items():
            entry = zipfile.ZipInfo(path, date_time=_EPOCH)
            entry.external_attr = 0o644 << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, data)
    return f"{dist}-{version}-py3-none-any.whl", buffer.getvalue()


def _tree_files(data: Mapping[str, Any], spec: "PackageSpec | None" = None) -> dict[str, bytes]:
    name, blob = wheel(str(data["version"]), spec)
    return {
        MANIFEST_FILE: json.dumps(data, indent=2, sort_keys=True).encode() + b"\n",
        f"wheels/{name}": blob,
    }


def build_tree(
    out: Path,
    *,
    arch: str = "x86_64",
    version: str | None = None,
    spec: "PackageSpec | None" = None,
) -> Path:
    """Write the package tree under ``out`` (created; must not exist) and return it."""
    data = manifest(arch=arch, version=version, spec=spec)
    for path, blob in _tree_files(data, spec).items():
        target = out.joinpath(*path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
        target.chmod(0o644)
    return out


def pack(tree: Path, archive: Path) -> Path:
    """The tree's regular files as a tar archive, sorted, with fixed times, owners and modes."""
    paths = sorted(p for p in tree.rglob("*") if p.is_file() and not p.is_symlink())
    with tarfile.open(archive, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in paths:
            data = path.read_bytes()
            info = tarfile.TarInfo(path.relative_to(tree).as_posix())
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    return archive


def _public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


@dataclass(frozen=True)
class Signed:
    """A detached signature over the identity and the certificate of the key that made it."""

    key_id: str
    signature: bytes
    certificate: bytes


def sign(
    identity: str,
    data: Mapping[str, Any],
    root: Ed25519PrivateKey,
    *,
    now: datetime | None = None,
) -> Signed:
    """Sign ``identity`` for the manifest ``data`` with a fresh ``oaf`` publisher key that
    ``root`` certifies for ``CERTIFICATE_DAYS``. The publisher key exists only inside this call."""
    if data["name"] not in {s.name for s in SPECS.values()}:
        raise ValueError("this signs the platform packages only")
    at = (now or datetime.now(UTC)).replace(microsecond=0)
    package = str(data["name"]).split("/", 1)[1]
    # The built-in package keeps its key id; any other names itself in its own.
    middle = "" if package == "builtin" else f"{package}-"
    key_id = f"{PLATFORM_PUBLISHER}-{middle}{data['version']}-{data['architectures'][0]}"
    publisher_key = Ed25519PrivateKey.generate()
    cert_payload = certificate_payload(
        publisher=PLATFORM_PUBLISHER,
        key_id=key_id,
        public_key=_public(publisher_key),
        not_before=at - timedelta(minutes=5),
        not_after=at + timedelta(days=CERTIFICATE_DAYS),
        root_public_key=_public(root),
    )
    root_fp = root_fingerprint(_public(root))
    certificate = envelope_bytes(
        CERTIFICATE_PAYLOAD_TYPE,
        cert_payload,
        [(root_fp, root.sign(pae(CERTIFICATE_PAYLOAD_TYPE, cert_payload)))],
    )
    payload = identity_payload(identity, str(data["name"]), str(data["version"]))
    signature = envelope_bytes(
        PACKAGE_PAYLOAD_TYPE,
        payload,
        [(key_id, publisher_key.sign(pae(PACKAGE_PAYLOAD_TYPE, payload)))],
    )
    return Signed(key_id, signature, certificate)


def platform_trust(root_fp: str) -> TrustRoot:
    """A trust root pinning ``root_fp`` with the platform publisher approved for it: what an
    installation trusts by default for the built-ins (ruling P3S-1)."""
    return TrustRoot(
        pinned_roots=frozenset({root_fp}),
        approved_publishers=frozenset(
            {ApprovedPublisher(publisher=PLATFORM_PUBLISHER, root_fingerprint=root_fp)}
        ),
    )


def write_mount(
    out: Path,
    root: Ed25519PrivateKey,
    *,
    arch: str = "x86_64",
    version: str | None = None,
    now: datetime | None = None,
    spec: "PackageSpec | None" = None,
) -> tuple[str, Path]:
    """Build, pack and sign the package and lay it out as a mount under ``out``. Returns the
    identity digest and the mount directory."""
    with tempfile.TemporaryDirectory(prefix="oaf-builtin-") as work:
        tree = build_tree(Path(work) / "tree", arch=arch, version=version, spec=spec)
        identity = identity_digest(tree)
        data = json.loads((tree / MANIFEST_FILE).read_bytes())
        mount = out / identity.removeprefix("sha256:")
        mount.mkdir(parents=True, exist_ok=False)
        pack(tree, mount / "package.oafx")
    signed = sign(identity, data, root, now=now)
    (mount / f"{signed.key_id}.sig").write_bytes(signed.signature)
    (mount / f"{signed.key_id}.cert").write_bytes(signed.certificate)
    return identity, mount


def verify_mount(mount: Path, trust: TrustRoot, *, spec: "PackageSpec | None" = None) -> str:
    """Verify a mount directory with the kernel's one verifier; its identity when it verifies,
    the verifier's ``ApiError`` otherwise. The identity must also be the directory's name."""
    signatures = [p.read_bytes() for p in sorted(mount.glob("*.sig"))]
    certificates = [p.read_bytes() for p in sorted(mount.glob("*.cert"))]
    with tempfile.TemporaryDirectory(prefix="oaf-builtin-verify-") as work:
        tree = safe_extract(mount / "package.oafx", Path(work) / "tree")
        verified = verify_package(tree, signatures, certificates, trust)
    # Only the package this place expects: the built-ins' directory holds ``oaf/builtin`` and
    # nothing else, and the assistant package is accepted only where assistant runs mount it.
    if verified.manifest.name != (spec or BUILTIN).name:
        raise ValueError("the mount does not hold the expected platform package")
    if verified.identity.removeprefix("sha256:") != mount.name:
        raise ValueError("the mount directory is not named for its identity")
    return verified.identity


def load_root_key(pem: bytes) -> Ed25519PrivateKey:
    """The platform root from its PEM text; ``ValueError`` for anything but an Ed25519 key."""
    key = load_pem_private_key(pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("the platform root is an Ed25519 key")
    return key


def _root_from_environment() -> Ed25519PrivateKey | None:
    """The root from ``OAF_PLATFORM_ROOT_KEY``, or ``None`` (with the reason on stderr) when it is
    unset or not an Ed25519 private key in PEM. Never prints the value."""
    pem = os.environ.get(ROOT_KEY_ENV, "")
    if not pem.strip():
        print(f"{ROOT_KEY_ENV} is not set", file=sys.stderr)
        return None
    try:
        return load_root_key(pem.encode())
    except (ValueError, TypeError, UnsupportedAlgorithm):
        print(f"{ROOT_KEY_ENV} is not an Ed25519 private key in PEM", file=sys.stderr)
        return None


def _unrecorded(spec: PackageSpec) -> list[str]:
    """What ``released.json`` disagrees with about releasing ``spec`` from this source at its
    manifest's version; empty when the record holds that version for exactly this content."""
    from oaf_box.builtin import released  # released imports this module

    return released.check(spec, released.load())


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m oaf_box.builtin.build")
    commands = parser.add_subparsers(dest="command", required=True)
    release = commands.add_parser("release", help="build, pack and sign with the platform root")
    release.add_argument("--out", type=Path, required=True)
    release.add_argument("--arch", choices=_ARCHES, default="x86_64")
    release.add_argument("--root-fingerprint", required=True)
    release.add_argument("--package", choices=sorted(SPECS), default="builtin")
    commands.add_parser("fingerprint", help="print the platform root's public fingerprint")
    version = commands.add_parser("version", help="print a package's recorded manifest version")
    version.add_argument("--package", choices=sorted(SPECS), required=True)
    check = commands.add_parser("verify", help="verify every mount under a directory")
    check.add_argument("--dir", type=Path, required=True)
    check.add_argument("--root-fingerprint", required=True)
    check.add_argument("--package", choices=sorted(SPECS), default="builtin")
    args = parser.parse_args(argv)
    if args.command in ("release", "version"):
        problems = _unrecorded(SPECS[args.package])
        if problems:
            for line in problems:
                print(line, file=sys.stderr)
            print("nothing was written", file=sys.stderr)
            return 4
        if args.command == "version":
            print(manifest(spec=SPECS[args.package])["version"])
            return 0
    if args.command in ("release", "fingerprint"):
        root = _root_from_environment()
        if root is None:
            return 2
        root_fp = root_fingerprint(_public(root))
        if args.command == "fingerprint":
            print(root_fp)
            return 0
        if root_fp != args.root_fingerprint:
            print(
                f"{ROOT_KEY_ENV} is not the root {args.root_fingerprint}; nothing was written",
                file=sys.stderr,
            )
            return 3
        identity, mount = write_mount(args.out, root, arch=args.arch, spec=SPECS[args.package])
        print(f"{identity} {mount}")
        print(f"root {root_fp}")
        return 0
    trust = platform_trust(args.root_fingerprint)
    mounts = sorted(p for p in args.dir.iterdir() if p.is_dir())
    if not mounts:
        print("no package mount to verify", file=sys.stderr)
        return 1
    for mount in mounts:
        print(f"verified {verify_mount(mount, trust, spec=SPECS[args.package])}")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
