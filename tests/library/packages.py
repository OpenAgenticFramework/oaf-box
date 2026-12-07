# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""Golden extension packages for the library tests: real wheels, signed with the kernel's test kit.

Every key is a kernel **test key** (``oaf_kernel.testing.m05_packages``), recomputable by anyone;
nothing here is a credential.

``GOLDEN_TOOLS`` is the source of ``acme_tools``, a pure-Python distribution whose functions are the
``oaf.tools`` entry points. ``build`` writes a package tree (manifest plus a ``wheels/``
wheelhouse), packs it, and signs its identity; ``mount`` lays it out the way the runner mounts a
package (``<packages_dir>/<hex>/package.oafx``, ``*.sig``, ``*.cert``).
"""

import base64
import hashlib
import io
import json
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oaf_kernel.contracts.m05_tools import PackageMount
from oaf_kernel.packages.identity import identity_digest
from oaf_kernel.packages.manifest import MANIFEST_FILE
from oaf_kernel.testing.m05_packages import (
    TEST_ROOT,
    Member,
    TestKey,
    certificate,
    pack,
    sign_identity,
)

from oaf_box.library import BoxPlatform
from oaf_box.library.prepare import mount_dir

__all__ = [
    "GOLDEN_TOOLS",
    "Built",
    "build",
    "golden_wheel",
    "manifest",
    "mount",
    "tool",
    "wheel",
]

#: The golden tools. ``record`` (when given) is a file the tool writes the idempotency key it
#: received to, so a test can see what reached the tool itself.
GOLDEN_TOOLS = """
import os
import sys


class Refused(Exception):
    def __init__(self, code, message=""):
        super().__init__(message)
        self.oaf_error_code = code


def _record(given, key):
    if "record" in given:
        with open(given["record"], "w") as handle:
            handle.write("" if key is None else key)


def echo(given, oaf_idempotency_key=None):
    _record(given, oaf_idempotency_key)
    return {"text": given.get("text", "")}


def keyed(given, oaf_idempotency_key=None):
    _record(given, oaf_idempotency_key)
    return {"text": given.get("text", "")}


def fail(given):
    raise Refused(given.get("code", "github.not_found"), given.get("message", "no such thing"))


def boom(given):
    raise RuntimeError("planted text: /secret/path " + given.get("text", ""))


def bad_output(given):
    return {"text": 5}


def env(given):
    return {"names": sorted(os.environ), "routes": {
        k: v for k, v in os.environ.items() if k.startswith("OAF_")
    }}


env_conn = env


def send_quiet(given):
    return {"id": "sent-2"}


def find_sent_outside(given, oaf_idempotency_key=None):
    return given["answer"]


def chatty(given):
    print("noise on stdout")
    sys.stdout.write("more noise")
    os.write(1, b"raw noise on fd 1")
    return {"text": "clean"}


def huge(given):
    return {"text": "x" * (9 * 1024 * 1024)}


def sleepy(given):
    import time

    time.sleep(given.get("seconds", 30))
    return {"text": "late"}


def _grandchild(given):
    import subprocess

    child = subprocess.Popen(["sleep", "120"], stdin=subprocess.DEVNULL)
    with open(given["record"], "w") as handle:
        handle.write(str(child.pid))


def spawner(given):
    import time

    _grandchild(given)
    time.sleep(60)
    return {"text": "late"}


def leaver(given):
    _grandchild(given)
    return {"text": "left one behind"}


def hold(given):
    import time

    with open(given["record"] + ".tmp", "w") as handle:
        handle.write(str(os.getpid()))
    os.rename(given["record"] + ".tmp", given["record"])
    deadline = time.monotonic() + given.get("seconds", 60)
    while not os.path.exists(given["release"]) and time.monotonic() < deadline:
        time.sleep(0.02)
    return {"text": "released"}


def send(given, oaf_idempotency_key=None):
    return {"id": "sent-1"}


def find_sent(given, oaf_idempotency_key=None):
    return given["answer"]
"""

_TEXT = {"type": "object", "properties": {"text": {"type": "string"}}}
_ANY = {"type": "object"}


def tool(
    name: str,
    *,
    effect: str = "read",
    input_schema: Mapping[str, Any] | None = None,
    output_schema: Mapping[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """One manifest tool; ``extra`` sets the optional fields (``accepts_idempotency_key``,
    ``connection_kind``, ``hosts``, ``reconcile_operation``)."""
    return {
        "name": name,
        "description": f"The golden {name}.",
        "schema_version": 1,
        "input_schema": dict(input_schema or _ANY),
        "output_schema": dict(output_schema or _ANY),
        "effect": effect,
        **extra,
    }


def manifest(
    tools: Iterable[Mapping[str, Any]],
    *,
    name: str = "acme/tools",
    version: str = "1.0.0",
    box: BoxPlatform | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """A manifest for this box image (``box`` defaults to the one running the tests)."""
    here = box or BoxPlatform.current()
    return {
        "name": name,
        "version": version,
        "manifest_schema_version": 1,
        "min_platform_version": "0.1.0",
        "runtime": "python",
        "architectures": [here.arch],
        "python": here.python,
        "abi": f"manylinux_2_17_{here.arch}",
        "tools": [dict(t) for t in tools],
        **overrides,
    }


def _record_hash(data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"sha256={digest}"


def wheel(
    dist: str,
    version: str,
    files: Mapping[str, str],
    *,
    entry_points: Mapping[str, str] | None = None,
    requires: Iterable[str] = (),
) -> tuple[str, bytes]:
    """A pure-Python wheel: its file name and bytes, built in memory (no build backend, so the
    tests need no network either)."""
    info = f"{dist}-{version}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n"
    metadata += "".join(f"Requires-Dist: {r}\n" for r in requires)
    contents = dict(files)
    contents[f"{info}/METADATA"] = metadata
    contents[f"{info}/WHEEL"] = (
        "Wheel-Version: 1.0\nGenerator: oaf-box-tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    if entry_points:
        lines = "".join(f"{n} = {target}\n" for n, target in entry_points.items())
        contents[f"{info}/entry_points.txt"] = f"[oaf.tools]\n{lines}"
    record = [
        f"{path},{_record_hash(text.encode())},{len(text.encode())}"
        for path, text in contents.items()
    ]
    record.append(f"{info}/RECORD,,")
    contents[f"{info}/RECORD"] = "\n".join(record) + "\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, text in contents.items():
            entry = zipfile.ZipInfo(path, date_time=(2026, 1, 1, 0, 0, 0))
            archive.writestr(entry, text)
    return f"{dist}-{version}-py3-none-any.whl", buffer.getvalue()


def golden_wheel(
    entry_points: Mapping[str, str], *, requires: Iterable[str] = ()
) -> tuple[str, bytes]:
    """``acme_tools`` 1.0.0 with ``entry_points`` (tool name to ``acme_tools:<function>``)."""
    return wheel(
        "acme_tools",
        "1.0.0",
        {"acme_tools/__init__.py": GOLDEN_TOOLS},
        entry_points=entry_points,
        requires=requires,
    )


@dataclass(frozen=True)
class Built:
    """A packed, signed package: its manifest, archive, identity, signature and certificate."""

    manifest: dict[str, Any]
    archive: Path
    identity: str
    signature: bytes
    certificate: bytes


def build(
    workdir: Path,
    the_manifest: Mapping[str, Any],
    wheels: Iterable[tuple[str, bytes]],
    *,
    root: TestKey = TEST_ROOT,
    tamper: bool = False,
) -> Built:
    """Pack and sign a package. With ``tamper``, the archive's manifest gains a byte after the
    identity was signed, so the archive no longer matches its signature."""
    data = dict(the_manifest)
    publisher = data["name"].split("/", 1)[0]
    key_id = f"{publisher}-1"
    signer = TestKey(f"publisher:{publisher}:{key_id}")
    files: dict[str, bytes] = {
        MANIFEST_FILE: json.dumps(data, indent=2, sort_keys=True).encode() + b"\n",
    }
    files.update({f"wheels/{name}": blob for name, blob in wheels})
    stem = f"{data['name'].replace('/', '-')}-{data['version']}"
    tree = workdir / f"{stem}.tree"
    for path, blob in files.items():
        target = tree.joinpath(*path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)
    identity = identity_digest(tree)
    if tamper:
        files[MANIFEST_FILE] += b" "
    archive = pack(
        workdir / f"{stem}{'-tampered' if tamper else ''}.oafx",
        [Member(path, blob) for path, blob in sorted(files.items())],
    )
    return Built(
        manifest=data,
        archive=archive,
        identity=identity,
        signature=sign_identity(identity, data["name"], data["version"], signer, key_id),
        certificate=certificate(root, publisher, signer, key_id),
    )


def mount(packages_dir: Path, built: Built, *, signatures: bool = True) -> PackageMount:
    """Lay ``built`` out as the runner mounts it and return the run's pin of it."""
    directory = mount_dir(packages_dir, built.identity)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "package.oafx").write_bytes(built.archive.read_bytes())
    if signatures:
        (directory / "key-1.sig").write_bytes(built.signature)
    (directory / "key-1.cert").write_bytes(built.certificate)
    hex16 = built.identity[7:23]
    return PackageMount(
        package=built.manifest["name"],
        package_version=built.manifest["version"],
        identity_digest=built.identity,
        archive_object=f"obj_test_archive_{hex16}",
        signature_objects=(f"obj_test_signature_{hex16}",),
    )
