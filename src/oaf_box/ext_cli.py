# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``oaf-ext``: pack and sign an extension package, and make a publisher root (ADR 0002; Gaps 5).

For a **third-party publisher**. The platform's own packages are built and signed by
``oaf_box.builtin.build`` in the release workflow, with the platform root only that workflow holds;
nothing here reads or writes that root.

* ``oaf-ext root-init --publisher <slug> --out <dir> [--key-id <id>] [--days <n>]`` makes a new
  publisher root and one publisher key certified by it, locally: ``<dir>/root.key`` and
  ``<dir>/publisher.key`` (Ed25519, PEM, mode ``0600``) and ``<dir>/<key id>.cert``. It prints the
  root's fingerprint, which the operator pins and approves the publisher for (M05 trust policy,
  R15). It refuses a directory that already holds any of those files, and the platform
  publisher's name. Keep ``root.key`` offline: it is needed only to certify another key.
* ``oaf-ext pack <dir> [--out <archive>]`` checks ``<dir>/oaf-extension.json`` with the kernel's
  manifest parser and writes the ``.oafx`` archive deterministically (sorted, fixed times, owners
  and modes). It prints the identity digest: the same tree always gives the same identity and
  the same bytes, whatever the files' times or the order they were written in.
* ``oaf-ext sign --key <file> --cert <file> <archive> [--out-dir <dir>]`` signs the archive's
  identity with the publisher key and writes ``<key id>.sig`` beside the archive (or in
  ``--out-dir``) with a copy of the certificate as ``<key id>.cert``: the layout a mount uses.
  It refuses a key that is not the certificate's, and a package whose name is not under the
  certificate's publisher.

No command prints, logs or echoes a private key; a key that cannot be read is named only by its
role.
"""

import argparse
import base64
import json
import os
import re
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
)
from oaf_kernel.contracts.m05_tools import PLATFORM_PUBLISHER
from oaf_kernel.errors import ApiError
from oaf_kernel.packages import identity_digest, parse_manifest, safe_extract
from oaf_kernel.packages.manifest import MANIFEST_FILE
from oaf_kernel.packages.verify import (
    CERTIFICATE_PAYLOAD_TYPE,
    PACKAGE_PAYLOAD_TYPE,
    certificate_payload,
    envelope_bytes,
    identity_payload,
    pae,
    parse_envelope,
    root_fingerprint,
)

from oaf_box.builtin.build import pack as pack_tree

__all__ = ["DEFAULT_DAYS", "main", "pack", "root_init", "sign"]

#: A publisher key's certificate is valid this long unless ``--days`` says otherwise.
DEFAULT_DAYS = 365
_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class CliError(Exception):
    """A refusal: printed to stderr, exit 2. Its text never holds a key."""


def _public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _pem(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _load_key(path: Path, role: str) -> Ed25519PrivateKey:
    try:
        key = load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        raise CliError(f"the {role} is not a readable, unencrypted Ed25519 key in PEM") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise CliError(f"the {role} is not an Ed25519 key")
    return key


# ------------------------------------------------------------------ root-init


def root_init(
    out: Path,
    publisher: str,
    *,
    key_id: str | None = None,
    days: int = DEFAULT_DAYS,
    now: datetime | None = None,
) -> str:
    """Make the root, the publisher key and its certificate under ``out``; the root's
    fingerprint."""
    if _SLUG.fullmatch(publisher) is None:
        raise CliError("a publisher is a lowercase slug: a-z, 0-9 and -")
    if publisher == PLATFORM_PUBLISHER:
        raise CliError("the platform publisher's root is not made here")
    key_id = key_id or f"{publisher}-1"
    if _KEY_ID.fullmatch(key_id) is None:
        raise CliError("a key id is 1-128 of A-Z a-z 0-9 . _ -")
    if not 0 < days <= 3650:
        raise CliError("a certificate is valid for 1 to 3650 days")
    files = (out / "root.key", out / "publisher.key", out / f"{key_id}.cert")
    if any(p.exists() for p in files):
        raise CliError("the directory already holds a root, a key or that certificate")
    root = Ed25519PrivateKey.generate()
    publisher_key = Ed25519PrivateKey.generate()
    at = (now or datetime.now(UTC)).replace(microsecond=0)
    payload = certificate_payload(
        publisher=publisher,
        key_id=key_id,
        public_key=_public(publisher_key),
        not_before=at - timedelta(minutes=5),
        not_after=at + timedelta(days=days),
        root_public_key=_public(root),
    )
    fingerprint = root_fingerprint(_public(root))
    certificate = envelope_bytes(
        CERTIFICATE_PAYLOAD_TYPE,
        payload,
        [(fingerprint, root.sign(pae(CERTIFICATE_PAYLOAD_TYPE, payload)))],
    )
    out.mkdir(parents=True, exist_ok=True)
    _write_private(files[0], _pem(root))
    _write_private(files[1], _pem(publisher_key))
    files[2].write_bytes(certificate)
    return fingerprint


# ------------------------------------------------------------------ pack


def pack(tree: Path, archive: Path) -> str:
    """Check the manifest, write the archive, and return the identity digest."""
    manifest_path = tree / MANIFEST_FILE
    if not manifest_path.is_file():
        raise CliError(f"the directory holds no {MANIFEST_FILE}")
    try:
        parse_manifest(manifest_path.read_bytes())
    except ApiError as refused:
        raise CliError(f"the manifest is refused: {refused.code}") from None
    if archive.resolve().is_relative_to(tree.resolve()):
        raise CliError("the archive cannot be written inside the package directory")
    identity = identity_digest(tree)
    archive.parent.mkdir(parents=True, exist_ok=True)
    pack_tree(tree, archive)
    return identity


# ------------------------------------------------------------------ sign


def _certificate_fields(raw: bytes) -> tuple[str, str, bytes]:
    try:
        envelope = parse_envelope(raw)
        if envelope.payload_type != CERTIFICATE_PAYLOAD_TYPE:
            raise ValueError("not a certificate")
        data = json.loads(envelope.payload)
        publisher, key_id = data["publisher"], data["key_id"]
        public_key = base64.b64decode(data["public_key"], validate=True)
    except (ValueError, KeyError, TypeError):
        raise CliError("the certificate is not a publisher key certificate") from None
    if not isinstance(publisher, str) or not isinstance(key_id, str):
        raise CliError("the certificate is not a publisher key certificate")
    if _KEY_ID.fullmatch(key_id) is None:
        raise CliError("the certificate's key id cannot name a file")
    return publisher, key_id, public_key


def sign(key_path: Path, cert_path: Path, archive: Path, out_dir: Path | None = None) -> str:
    """Sign the archive's identity; returns the identity. Writes ``<key id>.sig`` and
    ``<key id>.cert`` into ``out_dir`` (the archive's directory by default)."""
    key = _load_key(key_path, "publisher key")
    try:
        certificate = cert_path.read_bytes()
    except OSError:
        raise CliError("the certificate cannot be read") from None
    publisher, key_id, public_key = _certificate_fields(certificate)
    if public_key != _public(key):
        raise CliError("the key is not the one the certificate certifies")
    with tempfile.TemporaryDirectory(prefix="oaf-ext-") as work:
        try:
            tree = safe_extract(archive, Path(work) / "tree")
            manifest = parse_manifest((tree / MANIFEST_FILE).read_bytes())
        except (ApiError, OSError, ValueError):
            raise CliError("the archive is not an extension package") from None
        identity = identity_digest(tree)
    if manifest.publisher != publisher:
        raise CliError("the package is not under the certificate's publisher")
    payload = identity_payload(identity, manifest.name, manifest.version)
    signature = envelope_bytes(
        PACKAGE_PAYLOAD_TYPE, payload, [(key_id, key.sign(pae(PACKAGE_PAYLOAD_TYPE, payload)))]
    )
    target = out_dir or archive.parent
    target.mkdir(parents=True, exist_ok=True)
    (target / f"{key_id}.sig").write_bytes(signature)
    (target / f"{key_id}.cert").write_bytes(certificate)
    return identity


# ------------------------------------------------------------------ the command


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oaf-ext", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("root-init", help="make a publisher root and a certified key")
    init.add_argument("--publisher", required=True)
    init.add_argument("--out", type=Path, required=True)
    init.add_argument("--key-id")
    init.add_argument("--days", type=int, default=DEFAULT_DAYS)
    packing = commands.add_parser("pack", help="pack a package directory into a .oafx archive")
    packing.add_argument("dir", type=Path)
    packing.add_argument("--out", type=Path)
    signing = commands.add_parser("sign", help="sign an archive with a certified publisher key")
    signing.add_argument("--key", type=Path, required=True)
    signing.add_argument("--cert", type=Path, required=True)
    signing.add_argument("archive", type=Path)
    signing.add_argument("--out-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "root-init":
            fingerprint = root_init(args.out, args.publisher, key_id=args.key_id, days=args.days)
            print(f"root {fingerprint}")
            print("pin this root and approve the publisher for it; keep root.key offline")
        elif args.command == "pack":
            archive = args.out or Path(f"{args.dir.resolve().name}.oafx")
            print(f"{pack(args.dir, archive)} {archive}")
        else:
            print(sign(args.key, args.cert, args.archive, args.out_dir))
    except CliError as refused:
        print(f"oaf-ext: {refused}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
