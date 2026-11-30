"""Keep sandbox-written files from steering the agent process.

The sandbox can write anything in the workspace, and the agent process reads
those files outside the sandbox, holding secrets the sandbox must not see.
Two ways that leaks, and what stops each:

- A symlink in the workspace pointing at a host file (``SOUL.md ->
  /proc/self/environ``). An audit hook refuses any open whose path is inside
  the workspace and resolves outside it.
- Reading another process of the same user through ``/proc``. Marking the
  process non-dumpable makes its ``/proc/self`` files root-owned.

The symlink check resolves and then opens, so a sandbox racing it can still
win. It is a second line behind separate users and sealed files.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

# guarded workspace root -> roots a path inside it may resolve to
_GUARDED: dict[str, tuple[str, ...]] = {}
_hook_installed = False


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def _check(path: str) -> None:
    for root, allowed in _GUARDED.items():
        if not _within(path, root):
            continue
        real = os.path.realpath(path)
        if not any(_within(real, base) for base in allowed):
            raise PermissionError(
                f"Refusing to follow a link out of the workspace: {path}"
            )


def _audit(event: str, args: tuple) -> None:
    if event != "open" or not _GUARDED:
        return
    path = args[0]
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    if isinstance(path, str):
        _check(os.path.abspath(path))


def guard_workspace(workspace: Path, *allowed: Path) -> None:
    """Refuse opens that enter *workspace* and resolve outside it."""
    global _hook_installed
    root = os.path.abspath(workspace)
    bases = [os.path.realpath(root), *(os.path.realpath(p) for p in allowed)]
    _GUARDED[root] = tuple(bases)
    # Callers often resolve the workspace before joining a file name.
    _GUARDED[bases[0]] = tuple(bases)
    if not _hook_installed:
        sys.addaudithook(_audit)
        _hook_installed = True


def unguard_workspace(workspace: Path) -> None:
    """Undo :func:`guard_workspace` (tests)."""
    _GUARDED.pop(os.path.abspath(workspace), None)
    _GUARDED.pop(os.path.realpath(workspace), None)


def make_process_undumpable() -> None:
    """Hide this process's ``/proc`` files from its own user (Linux only)."""
    if not sys.platform.startswith("linux"):
        return
    pr_set_dumpable = 4
    if ctypes.CDLL(None, use_errno=True).prctl(pr_set_dumpable, 0, 0, 0, 0) != 0:
        logger.warning("Could not mark the process non-dumpable")
