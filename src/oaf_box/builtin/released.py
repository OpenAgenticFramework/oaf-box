# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""What each platform package version and tool schema version has been shipped as (ADR 0002 rule 7;
M05 section 2's immutable tool versions; OpenAgenticFramework#607).

``publisher/name@version`` names one identity digest forever, and a registered tool schema version
names one descriptor forever. An installation enforces both: ``oaf-platform-install`` refuses the
same package version with another identity (``package.version_conflict``) and the same tool schema
version with another descriptor (``package.manifest_invalid``). So a box build that changes a
platform package must give it a new version, and one that changes a tool's descriptor must give that
tool a new schema version -- or the next release cannot install it on an existing installation, and
the box, which runs only the code its image installs, refuses the package that installation kept
(``CodeMismatch``). Until this record, every build of ``oaf/assistant`` was ``0.1.0`` with all its
tools at schema version 1, across seventeen changes to its manifest: an upgrade across any of them
left the assistant unable to start.

``released.json`` beside this module is the record, append-only: per package, the content digest
each version names and the descriptor digest each ``tool@schema_version`` names. ``check`` answers
what the source tree disagrees with it about; ``tests/builtin/test_released.py`` requires none.
After a deliberate change, bump the version (and each changed tool's schema version) in the
package's ``oaf-extension.json`` and run ``python -m oaf_box.builtin.released record``, which adds
the new entries and refuses to change a recorded one.

The content digest covers everything the package's identity covers except the version itself: the
manifest without ``version`` (and without the per-build ``architectures`` and ``abi``), the wheel's
modules, entry points and summary. A tool's descriptor digest is its manifest entry, canonically
serialised.
"""

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Mapping
from importlib.resources import files
from pathlib import Path
from typing import Any

from oaf_kernel.packages.manifest import MANIFEST_FILE, semver_key

from oaf_box.builtin.build import SPECS, PackageSpec

__all__ = ["RECORD", "check", "content_digest", "load", "record", "tool_digests"]

#: The record's path: beside this module, shipped with it.
RECORD = Path(str(files("oaf_box.builtin").joinpath("released.json")))

Reader = Callable[[str], bytes]


def _reader(spec: PackageSpec) -> Reader:
    return lambda name: files(spec.source).joinpath(name).read_bytes()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _manifest(read: Reader) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(read(MANIFEST_FILE))
    return data


def content_digest(spec: PackageSpec, read: Reader | None = None) -> str:
    """Everything that makes the package's identity but its version (module docstring)."""
    read = read or _reader(spec)
    data = {
        k: v for k, v in _manifest(read).items() if k not in ("version", "architectures", "abi")
    }
    h = hashlib.sha256()
    for part in (
        _canonical(data),
        _canonical(dict(spec.entry_points)),
        spec.summary.encode(),
        *(read(f"{module}.py") for module in spec.modules),
    ):
        h.update(hashlib.sha256(part).digest())
    return "sha256:" + h.hexdigest()


def tool_digests(spec: PackageSpec, read: Reader | None = None) -> dict[str, str]:
    """``{"<tool>@<schema_version>": digest}`` for every tool of the package's manifest."""
    read = read or _reader(spec)
    return {
        f"{t['name']}@{t['schema_version']}": _sha(_canonical(t)) for t in _manifest(read)["tools"]
    }


def version(spec: PackageSpec, read: Reader | None = None) -> str:
    return str(_manifest(read or _reader(spec))["version"])


def load(path: Path = RECORD) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text())
    return data


def check(spec: PackageSpec, recorded: Mapping[str, Any], read: Reader | None = None) -> list[str]:
    """What the source of ``spec`` disagrees with the record about; empty when nothing."""
    entry = recorded.get(spec.name)
    if not isinstance(entry, Mapping):
        return [f"{spec.name}: no record"]
    versions: Mapping[str, str] = entry.get("versions", {})
    tools: Mapping[str, str] = entry.get("tools", {})
    problems = []
    current, digest = version(spec, read), content_digest(spec, read)
    held = versions.get(current)
    newest = max(versions, key=semver_key, default=None)
    if held is None:
        problems.append(
            f"{spec.name}@{current} is not recorded: run `python -m oaf_box.builtin.released "
            "record` once the version is final"
        )
    elif held != digest:
        problems.append(
            f"{spec.name}@{current} was shipped with other content: bump the version in "
            "oaf-extension.json (ADR 0002 rule 7; an installation refuses it as "
            "package.version_conflict)"
        )
    # Always, recorded or not: the source must be the newest version, or be about to become it. An
    # installation pins the newest stored copy, so a source back on an earlier recorded version
    # (its content reverted, and so matching that version's record) would build a package every
    # installation already holding the later one never uses.
    if newest is not None and (
        semver_key(current) < semver_key(newest)
        or (held is None and semver_key(current) == semver_key(newest))
    ):
        problems.append(
            f"{spec.name}@{current} is not newer than the recorded {newest}: an installation "
            "pins the newest stored copy, so a lower version would never be used"
        )
    for key, value in sorted(tool_digests(spec, read).items()):
        was = tools.get(key)
        if was is None:
            problems.append(f"{spec.name} {key} is not recorded")
        elif was != value:
            problems.append(
                f"{spec.name} {key} was shipped with another descriptor: bump its schema_version "
                "(an installation refuses it as package.manifest_invalid)"
            )
    return problems


def record(spec: PackageSpec, recorded: dict[str, Any], read: Reader | None = None) -> list[str]:
    """Add the source's version and tool versions to ``recorded``; refuse to change one."""
    refused = [p for p in check(spec, recorded, read) if "shipped with" in p or "not newer" in p]
    if refused:
        return refused
    entry = recorded.setdefault(spec.name, {"versions": {}, "tools": {}})
    entry["versions"][version(spec, read)] = content_digest(spec, read)
    entry["tools"].update(tool_digests(spec, read))
    entry["versions"] = dict(sorted(entry["versions"].items(), key=lambda kv: semver_key(kv[0])))
    entry["tools"] = dict(sorted(entry["tools"].items()))
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m oaf_box.builtin.released")
    parser.add_argument("command", choices=("check", "record"))
    args = parser.parse_args(argv)
    recorded = load()
    problems = []
    for spec in SPECS.values():
        problems += (check if args.command == "check" else record)(spec, recorded)
    if args.command == "record" and not problems:
        RECORD.write_text(json.dumps(recorded, indent=2) + "\n")
    for line in problems:
        print(line, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
