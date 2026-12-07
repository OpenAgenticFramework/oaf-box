# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AInvirion - Xpertians

"""``files.list``, ``files.read`` and ``files.write``: confined to the checkout (M05 slice 2).

Every path the agent gives is relative to the checkout (``/w/repo`` in a box). A path is refused
with ``tool.path_outside_workspace`` when it is absolute, when it normalises outside the checkout
(``..``), when a symbolic link anywhere along it resolves outside the checkout, or when it names
anything under a ``.git`` directory: the repository's own metadata is not part of the workspace the
agent edits, and ``.git/config`` and ``.git/hooks`` are where a write would change what git does.

Sizes are capped: ``files.read`` refuses a file over ``MAX_READ_BYTES`` and ``files.write`` content
over ``MAX_WRITE_BYTES`` (both ``tool.file_too_large``); ``files.list`` returns at most
``MAX_LIST_ENTRIES`` paths and says when it stopped early.
"""

import os
import stat
from pathlib import Path, PurePosixPath
from typing import Any

from oaf_box.tools.errors import ToolFailure

__all__ = ["MAX_LIST_ENTRIES", "MAX_READ_BYTES", "MAX_WRITE_BYTES", "Workspace"]

MAX_READ_BYTES = 256 * 1024
MAX_WRITE_BYTES = 1024 * 1024
MAX_LIST_ENTRIES = 1000

_DOT_GIT = ".git"


def _outside(why: str) -> ToolFailure:
    # The message names the rule, never the path: a path is agent input and may be anything.
    return ToolFailure("tool.path_outside_workspace", why)


class Workspace:
    """The checkout the three file tools work in."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(os.path.realpath(root))

    # --- confinement -----------------------------------------------------------------------

    def resolve(self, given: str) -> Path:
        """The real path ``given`` names under the checkout, or ``tool.path_outside_workspace``.

        Checked twice: lexically (absolute, ``..``, ``.git``) and after every symbolic link along
        the path is resolved (it must still be under the checkout, and not under ``.git``). A path
        that does not exist yet resolves as far as it exists, which is what a write needs.
        """
        if "\x00" in given:
            raise _outside("a path holds no NUL character")
        pure = PurePosixPath(given)
        if pure.is_absolute():
            raise _outside("paths are relative to the checkout; absolute paths are refused")
        normal = PurePosixPath(os.path.normpath(given))
        if normal.parts and normal.parts[0] == "..":
            raise _outside("the path leaves the checkout")
        if _DOT_GIT in normal.parts:
            raise _outside("the repository's .git directory is not part of the workspace")
        real = Path(os.path.realpath(self.root / normal))
        if real != self.root and self.root not in real.parents:
            raise _outside("the path reaches outside the checkout through a symbolic link")
        if _DOT_GIT in real.relative_to(self.root).parts:
            raise _outside("the repository's .git directory is not part of the workspace")
        return real

    def relative(self, real: Path) -> str:
        return real.relative_to(self.root).as_posix() or "."

    # --- the tools -------------------------------------------------------------------------

    def list(self, args: dict[str, Any]) -> dict[str, Any]:
        start = self.resolve(str(args.get("path", ".")))
        if not start.is_dir():
            raise ToolFailure("tool.input_invalid", "the path is not a directory of the checkout")
        paths: list[str] = []
        truncated = False
        for current, dirnames, filenames in os.walk(start, followlinks=False):
            here = Path(current)
            # Never descend into .git, and walk in a stable order.
            dirnames[:] = sorted(d for d in dirnames if d != _DOT_GIT)
            # A symbolic link to a directory is listed as an entry and never followed.
            entries = [d for d in dirnames if (here / d).is_symlink()] + list(filenames)
            dirnames[:] = [d for d in dirnames if not (here / d).is_symlink()]
            for name in sorted(entries):
                if len(paths) >= MAX_LIST_ENTRIES:
                    truncated = True
                    break
                paths.append((here / name).relative_to(self.root).as_posix())
            if truncated:
                break
        return {"paths": paths, "truncated": truncated}

    def read(self, args: dict[str, Any]) -> dict[str, Any]:
        real = self.resolve(str(args["path"]))
        try:
            fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            raise ToolFailure("tool.input_invalid", "there is no file at that path") from None
        except IsADirectoryError:
            raise ToolFailure("tool.input_invalid", "the path is a directory") from None
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            os.close(fd)
            raise ToolFailure("tool.input_invalid", "the path is not a regular file")
        with os.fdopen(fd, "rb") as handle:
            if info.st_size > MAX_READ_BYTES:
                raise ToolFailure(
                    "tool.file_too_large", f"files.read reads at most {MAX_READ_BYTES} bytes"
                )
            data = handle.read(MAX_READ_BYTES + 1)
        if len(data) > MAX_READ_BYTES:  # grew after the size check
            raise ToolFailure(
                "tool.file_too_large", f"files.read reads at most {MAX_READ_BYTES} bytes"
            )
        return {"content": data.decode("utf-8", errors="replace")}

    def write(self, args: dict[str, Any]) -> dict[str, Any]:
        data = str(args["content"]).encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise ToolFailure(
                "tool.file_too_large", f"files.write writes at most {MAX_WRITE_BYTES} bytes"
            )
        real = self.resolve(str(args["path"]))
        if real == self.root:
            raise ToolFailure("tool.input_invalid", "the path is the checkout itself")
        real.parent.mkdir(parents=True, exist_ok=True)
        # The directories just made held no link, but check again rather than assume it.
        if self.resolve(self.relative(real.parent)) != real.parent:
            raise _outside("the path reaches outside the checkout through a symbolic link")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(real, flags, 0o644)
        except IsADirectoryError:
            raise ToolFailure("tool.input_invalid", "the path is a directory") from None
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return {"path": self.relative(real), "bytes": len(data)}
