# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Box start for extension packages (ADR 0002 rules 5 and 6; M05 ``ToolRunner.prepare_box``).

For each mounted package, in this order, and for **every** mount before any is installed:

1. read the mount: ``<packages_dir>/<64 hex of the identity>/`` holds ``package.oafx`` (the
   archive), one or more ``*.sig`` signature envelopes and the publisher certificates ``*.cert``;
2. extract the archive with the kernel's ``safe_extract`` into a fresh directory;
3. run the kernel's one verifier, ``verify_package``, against the trust root the **runner** supplies
   (never one read from a package): identity digest, signature, chain, revocation, publisher;
4. check the verified identity, name and version are the mount's (``package.digest_mismatch``);
5. check the manifest's runtime, Python tag, ABI tag and architectures against this box image
   (``tool.abi_mismatch``).

Then, per package, install it **offline** into its own virtual environment with ``uv`` (``--offline
--no-index --find-links <tree>/wheels``, every proxy setting pointed at a closed port, so an
attempt to fetch fails rather than reaches out), and check the code against the manifest: the
``oaf.tools`` entry points the installed distributions declare must be exactly the manifest's tool
names (``tool.manifest_mismatch``). Entry points are read from the installed metadata files, so no
package code runs here; it runs only when a tool is called.

**No venv is reused.** Every start builds each package's venv afresh, in a directory nothing has
used before, from the wheelhouse of the archive whose signature it has just verified, and then
takes write permission off every file and directory. Nothing stored on disk is trusted: in a box,
anything a tool can reach is writable by tools of the same user, so a cached venv, its RECORD files
and a marker beside it could all be rewritten together. ADR 0002 rule 5 allows a runner cache; one
would have to check every installed file against the signed wheels, and the measured cost of a
fresh build (about 135 ms a package) does not justify that yet. The signature is verified at every
start.

Every refusal is an ``ApiError`` with a catalogued M05 code and never echoes package content.
"""

import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from importlib.metadata import distributions
from pathlib import Path

from oaf_kernel.contracts.m05_tools import ERROR_CODES, PackageMount, ToolDescriptor, TrustRoot
from oaf_kernel.errors import ApiError
from oaf_kernel.packages import ExtensionManifest, safe_extract, verify_package
from oaf_kernel.packages.manifest import tool_descriptors

__all__ = [
    "ARCHIVE_FILE",
    "CERTIFICATE_SUFFIX",
    "ENTRY_POINT_GROUP",
    "INSTALL_TIMEOUT_S",
    "PACKAGES_DIR",
    "SIGNATURE_SUFFIX",
    "TRUST_DIR",
    "TRUST_FILE",
    "WHEELHOUSE_DIR",
    "BoxPlatform",
    "PreparedPackage",
    "mount_dir",
    "prepare_packages",
    "read_trust_root",
]

#: Where the runner mounts packages and the trust root, read-only (P3-2e).
PACKAGES_DIR = Path("/oaf/packages")
TRUST_DIR = Path("/oaf/trust")
#: The trust root's file under ``TRUST_DIR``: a ``TrustRoot`` as JSON.
TRUST_FILE = "trust.json"
#: What a package mount holds.
ARCHIVE_FILE = "package.oafx"
SIGNATURE_SUFFIX = ".sig"
CERTIFICATE_SUFFIX = ".cert"
#: The package's wheelhouse, a directory of the tree (ADR 0002 rule 3).
WHEELHOUSE_DIR = "wheels"
#: The entry point group a package's tools are declared in (ADR 0002 rule 6).
ENTRY_POINT_GROUP = "oaf.tools"
#: One package's offline install may take this long.
INSTALL_TIMEOUT_S = 300.0

_ENVELOPE_MAX_BYTES = 1 << 20
_MAX_ENVELOPES = 32
_ABI = re.compile(r"^(manylinux|musllinux)_(\d+)_(\d+)_(x86_64|aarch64)$")
_CLOSED_PORT = "http://127.0.0.1:9"


def _error(code: str) -> ApiError:
    return ApiError(code, status=ERROR_CODES[code])


@dataclass(frozen=True)
class BoxPlatform:
    """What this box image runs a package on: a CPython tag (``cp312``), the machine
    (``x86_64``), and the C library and its version (``("glibc", (2, 39))``), or ``None`` when it
    cannot be read, which refuses every ABI tag."""

    python: str
    arch: str
    libc: tuple[str, tuple[int, int]] | None

    @classmethod
    def current(cls) -> "BoxPlatform":
        """The interpreter and image this process runs on."""
        name, version = platform.libc_ver()
        libc: tuple[str, tuple[int, int]] | None = None
        parts = version.split(".")
        if name == "glibc" and len(parts) >= 2 and all(p.isdigit() for p in parts[:2]):
            libc = ("glibc", (int(parts[0]), int(parts[1])))
        return cls(
            python=f"cp{sys.version_info.major}{sys.version_info.minor}",
            arch=platform.machine(),
            libc=libc,
        )

    def runs(self, manifest: ExtensionManifest) -> bool:
        """Whether a package built for ``manifest``'s runtime, Python, ABI and architectures runs
        here. A ``manylinux_X_Y`` tag needs glibc X.Y or newer; ``musllinux`` needs musl."""
        if manifest.runtime != "python" or manifest.python != self.python:
            return False
        if self.arch not in manifest.architectures:
            return False
        match = _ABI.fullmatch(manifest.abi)
        if match is None or match.group(4) != self.arch or self.libc is None:
            return False
        family = "glibc" if match.group(1) == "manylinux" else "musl"
        libc_name, libc_version = self.libc
        return family == libc_name and (int(match.group(2)), int(match.group(3))) <= libc_version


@dataclass(frozen=True)
class PreparedPackage:
    """A verified, installed package: its identity, manifest, the venv interpreter its tools run
    under, each tool's descriptor, and each tool name's entry point (``module:attribute``)."""

    identity: str
    manifest: ExtensionManifest
    python: Path
    descriptors: tuple[ToolDescriptor, ...]
    entry_points: dict[str, str]


def mount_dir(packages_dir: Path, identity: str) -> Path:
    """``<packages_dir>/<64 hex>`` for ``sha256:<64 hex>``: the identity without its ``sha256:``
    prefix, so the directory name holds no ``:`` (which a ``docker -v`` mount cannot carry)."""
    return packages_dir / identity.removeprefix("sha256:")


def read_trust_root(trust_dir: Path = TRUST_DIR) -> TrustRoot:
    """The runner-supplied trust root, ``<trust_dir>/trust.json`` as a ``TrustRoot``.

    ``trust.root_not_found`` when it is missing, unreadable or not a valid ``TrustRoot``: without a
    trust root no package can be verified, so the box must not start one."""
    try:
        with (trust_dir / TRUST_FILE).open("rb") as handle:
            raw = handle.read(_ENVELOPE_MAX_BYTES + 1)
        if len(raw) > _ENVELOPE_MAX_BYTES:
            raise ValueError("too large")
        return TrustRoot.model_validate_json(raw)
    except (OSError, ValueError):
        raise _error("trust.root_not_found") from None


def _read_envelopes(directory: Path, suffix: str) -> list[bytes]:
    found: list[bytes] = []
    for entry in sorted(directory.iterdir()):
        if entry.suffix != suffix or entry.is_symlink() or not entry.is_file():
            continue
        if len(found) >= _MAX_ENVELOPES:
            raise _error("package.signature_invalid")
        with entry.open("rb") as handle:
            raw = handle.read(_ENVELOPE_MAX_BYTES + 1)
        if len(raw) > _ENVELOPE_MAX_BYTES:
            raise _error("package.signature_invalid")
        found.append(raw)
    return found


@dataclass(frozen=True)
class _Verified:
    mount: PackageMount
    tree: Path
    manifest: ExtensionManifest


def _verify(
    mount: PackageMount, packages_dir: Path, trust: TrustRoot, box: BoxPlatform, work: Path
) -> _Verified:
    directory = mount_dir(packages_dir, mount.identity_digest)
    archive = directory / ARCHIVE_FILE
    if archive.is_symlink() or not archive.is_file():
        raise _error("package.not_found")
    signatures = _read_envelopes(directory, SIGNATURE_SUFFIX)
    certificates = _read_envelopes(directory, CERTIFICATE_SUFFIX)
    if not signatures:
        raise _error("package.signature_invalid")
    tree = safe_extract(archive, work / f"tree-{uuid.uuid4().hex}")
    verified = verify_package(tree, signatures, certificates, trust)
    manifest = verified.manifest
    pinned = (mount.identity_digest, mount.package, mount.package_version)
    if (verified.identity, manifest.name, manifest.version) != pinned:
        # The archive verifies, but it is not the package version the run pinned.
        raise _error("package.digest_mismatch")
    if not box.runs(manifest):
        raise _error("tool.abi_mismatch")
    return _Verified(mount, tree, manifest)


def _uv_env(scratch: Path) -> dict[str, str]:
    """``uv``'s whole environment: no inherited setting, no config file, no Python download, and
    every proxy a closed port, so nothing it does can fetch."""
    closed = {name: _CLOSED_PORT for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
    return {
        "PATH": os.defpath,
        "HOME": str(scratch),
        "UV_CACHE_DIR": str(scratch / "uv-cache"),
        "UV_NO_CONFIG": "1",
        "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_NO_PROGRESS": "1",
        **closed,
        **{name.lower(): value for name, value in closed.items()},
    }


def _run_uv(uv: Path, args: list[str], scratch: Path) -> bool:
    try:
        done = subprocess.run(
            [str(uv), *args],
            env=_uv_env(scratch),
            cwd=scratch,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=INSTALL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def _site_packages(venv: Path) -> Path:
    found = sorted((venv / "lib").glob("python3*/site-packages"))
    if len(found) != 1:
        raise _error("tool.manifest_mismatch")
    return found[0]


def _install(verified: _Verified, venv_root: Path, uv: Path, work: Path) -> Path:
    """A fresh venv for the package, built offline from the wheelhouse of the archive verified at
    this start, in a directory nothing has used before. Nothing already on disk is reused: in a box
    every directory a tool can reach is writable by tools of the same user, so a cached venv, its
    RECORD files and any marker beside it could all have been rewritten together."""
    identity = verified.mount.identity_digest
    wheelhouse = verified.tree / WHEELHOUSE_DIR
    wheels = sorted(str(w) for w in wheelhouse.glob("*.whl")) if wheelhouse.is_dir() else []
    if not wheels:
        raise _error("tool.manifest_mismatch")  # no code at all: no tool can match
    venv_root.mkdir(parents=True, exist_ok=True)
    target = venv_root / f"{identity.removeprefix('sha256:')}.{uuid.uuid4().hex}"
    scratch = Path(tempfile.mkdtemp(prefix="uv-", dir=work))
    python = target / "bin" / "python"
    ok = _run_uv(uv, ["venv", "--quiet", "--python", sys.executable, str(target)], scratch)
    ok = ok and _run_uv(
        uv,
        [
            "pip",
            "install",
            "--quiet",
            "--offline",
            "--no-index",
            "--find-links",
            str(wheelhouse),
            "--python",
            str(python),
            *wheels,
        ],
        scratch,
    )
    if not ok:
        _remove(target)
        # The wheelhouse does not install offline on this image: the payload is not the
        # self-contained code its manifest promises.
        raise _error("tool.manifest_mismatch")
    _freeze(target)
    return target


def _freeze(tree: Path) -> None:
    """Take write permission off every file and directory of the venv, so a tool's own process
    cannot write it by accident (a process of the same user could restore the bit, which is why no
    venv is ever reused across starts)."""
    for path in [*tree.rglob("*"), tree]:
        if path.is_symlink():
            continue
        mode = path.stat().st_mode
        path.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def _remove(tree: Path) -> bool:
    """Remove a (frozen) venv; ``False`` when it cannot be removed (a read-only mount)."""
    if not tree.exists() and not tree.is_symlink():
        return True
    if tree.is_symlink() or not tree.is_dir():
        try:
            tree.unlink()
        except OSError:
            return False
        return True
    try:
        for path in [tree, *tree.rglob("*")]:
            if path.is_dir() and not path.is_symlink():
                path.chmod(path.stat().st_mode | stat.S_IWUSR | stat.S_IXUSR)
        shutil.rmtree(tree)
    except OSError:
        return False
    return True


def _entry_points(venv: Path) -> dict[str, str]:
    """The ``oaf.tools`` entry points the venv's distributions declare, read from their metadata
    files only (nothing is imported). A name declared twice is a mismatch."""
    declared: dict[str, str] = {}
    for dist in distributions(path=[str(_site_packages(venv))]):
        for ep in dist.entry_points.select(group=ENTRY_POINT_GROUP):
            if ep.name in declared:
                raise _error("tool.manifest_mismatch")
            declared[ep.name] = ep.value
    return declared


def prepare_packages(
    mounts: list[PackageMount],
    trust: TrustRoot,
    *,
    packages_dir: Path,
    venv_root: Path,
    work: Path,
    uv: Path,
    box: BoxPlatform,
) -> list[PreparedPackage]:
    """Verify every mount, then install and check each one; any refusal refuses them all."""
    verified = [_verify(m, packages_dir, trust, box, work) for m in mounts]
    prepared: list[PreparedPackage] = []
    for one in verified:
        venv = _install(one, venv_root, uv, work)
        declared = _entry_points(venv)
        if set(declared) != {tool.name for tool in one.manifest.tools}:
            raise _error("tool.manifest_mismatch")
        prepared.append(
            PreparedPackage(
                identity=one.mount.identity_digest,
                manifest=one.manifest,
                python=venv / "bin" / "python",
                descriptors=tuple(tool_descriptors(one.manifest, one.mount.identity_digest)),
                entry_points=declared,
            )
        )
    return prepared
