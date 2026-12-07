# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""The box image's entry point, ``oaf-box-entry <command>``: verify the built-ins, then exec.

At every container start, before anything else runs, every package mount under
``OAF_BUILTIN_DIR`` (``/opt/oaf/builtin``) is verified with the kernel's one verifier against the
root ``OAF_PLATFORM_ROOT_FINGERPRINT`` the image was built for. If any mount fails, the root is
unset or there is no mount at all, the box **refuses to start** (exit 70, one fixed line on
stderr) and the command is never run. Otherwise the process becomes the command (``exec``): the
box agent, ``oaf-box-diagnostic`` by default, keeps this PID, its signals and its exit status.
"""

import os
import sys
from collections.abc import Sequence
from pathlib import Path

from oaf_kernel.errors import ApiError
from pydantic import ValidationError

from oaf_box.builtin.build import platform_trust, verify_mount

__all__ = ["BUILTIN_DIR_ENV", "EXIT_REFUSED", "ROOT_FINGERPRINT_ENV", "main"]

BUILTIN_DIR_ENV = "OAF_BUILTIN_DIR"
ROOT_FINGERPRINT_ENV = "OAF_PLATFORM_ROOT_FINGERPRINT"
DEFAULT_BUILTIN_DIR = "/opt/oaf/builtin"
#: EX_SOFTWARE, the code the image checks already use for a box that must not run.
EXIT_REFUSED = 70


def _refuse(why: str) -> int:
    print(f"oaf-box: refusing to start: {why}", file=sys.stderr)
    return EXIT_REFUSED


def main(argv: Sequence[str] | None = None) -> int:
    command = list(sys.argv[1:] if argv is None else argv)
    if not command:
        return _refuse("no command to run")
    fingerprint = os.environ.get(ROOT_FINGERPRINT_ENV, "")
    directory = Path(os.environ.get(BUILTIN_DIR_ENV, DEFAULT_BUILTIN_DIR))
    try:
        trust = platform_trust(fingerprint)
        mounts = sorted(p for p in directory.iterdir() if p.is_dir())
        if not mounts:
            return _refuse("no built-in package to verify")
        for mount in mounts:
            verify_mount(mount, trust)
    except (ApiError, ValidationError, ValueError, OSError):
        return _refuse("the built-in tools do not verify against the platform root")
    sys.stdout.flush()
    sys.stderr.flush()
    os.execvp(command[0], command)
    return EXIT_REFUSED  # pragma: no cover - execvp does not return


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
