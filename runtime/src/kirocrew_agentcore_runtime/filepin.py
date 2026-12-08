"""Keep the files a first chat executes resident across a V2 snapshot restore.

Runtime V2 starts every session from a memory snapshot taken after the page
cache is dropped, so a file that is merely read before the snapshot comes back
cold: each first read after restore is a lazy fetch from the image. Pages that
a live process has MAPPED and touched are part of that process's memory, and
they come back resident with it (measured by the snapprofile study; that the
pages also serve OTHER processes reading the same file is the expectation from
shared page-cache pages, to be confirmed on V2). So the build warmup's
``memory`` call maps these files in the long-lived runtime process, and the
kiro-cli binary the gateway execs and the KAS engine files it loads would then
read from memory.

The mapping is made with the C ``mmap`` directly so the descriptor can be
closed at once: a Python ``mmap`` object keeps a descriptor open per file, and
the KAS engine alone is about a thousand files. The mappings are deliberately
never unmapped; they live as long as the process.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import mmap
import os
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Final

_LOGGER = logging.getLogger(__name__)

#: Paths pinned when ``KIROCREW_PIN_PATHS`` is unset, in priority order (the
#: byte ceiling drops what does not fit from the end): the bundled KAS engine
#: and the Kiro CLI that a first chat starts, then the embedding model the
#: gateway loads at start and git, which the team-context sync runs first.
DEFAULT_PATHS: Final = (
    "/opt/kirocrew-kas",
    "/usr/local/bin/kiro-cli",
    "/usr/local/bin/kiro-cli-chat",
    "/opt/kirocrew/models",
    "/usr/bin/git",
    "/usr/lib/git-core",
)
#: A ceiling so a misconfigured path list cannot pin the whole image. Pinned
#: pages are resident in every session restored from the snapshot, so they
#: count toward each session's memory.
MAX_BYTES: Final = 1536 * 1024 * 1024

_PROT_READ: Final = 0x1
_MAP_SHARED: Final = 0x01
_MAP_FAILED: Final = ctypes.c_void_p(-1).value

#: Every mapping made, kept so nothing is ever unmapped while the server lives.
_PINNED: list[tuple[int, int]] = []


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_long,
    ]
    return libc


def _regular_files(paths: Iterable[str]) -> Iterator[Path]:
    for raw in paths:
        root = Path(raw)
        if root.is_file() and not root.is_symlink():
            yield root
        elif root.is_dir():
            for directory, _dirs, names in os.walk(root):
                for name in sorted(names):
                    path = Path(directory, name)
                    if path.is_file() and not path.is_symlink():
                        yield path


def configured_paths(environment: Mapping[str, str]) -> tuple[str, ...]:
    """The paths to pin: ``KIROCREW_PIN_PATHS`` (``:``-separated) or the defaults.

    ``KIROCREW_PIN_FILES=0`` turns pinning off.
    """
    if environment.get("KIROCREW_PIN_FILES", "1") == "0":
        return ()
    value = environment.get("KIROCREW_PIN_PATHS")
    if value is None:
        return DEFAULT_PATHS
    return tuple(part for part in value.split(":") if part)


def pin(
    paths: Iterable[str],
    *,
    max_bytes: int = MAX_BYTES,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[int, int]:
    """Map and touch every regular file under ``paths``; return (files, bytes).

    Stops at ``deadline`` (a ``clock`` reading), keeping what it pinned.
    Never raises: a file that cannot be mapped is skipped, and a host without
    a C library mmap pins nothing.
    """
    try:
        libc = _libc()
    except (OSError, AttributeError):
        return 0, 0
    page = mmap.PAGESIZE
    files = total = 0
    for path in _regular_files(paths):
        if deadline is not None and clock() >= deadline:
            break
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size == 0 or total + size > max_bytes:
            continue
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
        except OSError:
            continue
        try:
            address = libc.mmap(None, size, _PROT_READ, _MAP_SHARED, descriptor, 0)
        finally:
            os.close(descriptor)
        if address is None or address == _MAP_FAILED:
            continue
        # One byte per page faults the whole file in; the mapping keeps it.
        for offset in range(0, size, page):
            ctypes.c_char.from_address(address + offset).value  # noqa: B018
        _PINNED.append((address, size))
        files += 1
        total += size
    return files, total
