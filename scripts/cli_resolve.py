"""Platform-aware command resolution helper (stdlib only).

Resolves Node/npm/npx and other CLI executables cleanly across Windows, Linux,
and macOS using ``shutil.which`` without shell interpolation or hardcoded paths.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil


def resolve_executable(
    name: str,
    *,
    platform_name: str | None = None,
    which=shutil.which,
) -> str:
    """Resolve an executable path for subprocess argument-array execution.

    On Windows (``nt``), checks ``<name>.cmd`` and ``<name>.exe`` before ``<name>``
    when no extension is supplied, preventing PowerShell/CreateProcess failures
    for shims such as ``npm`` and ``npx``.

    Raises:
        FileNotFoundError: when no matching executable is found on ``PATH``.
    """
    plat = platform_name if platform_name is not None else os.name
    base = Path(name)
    candidates: list[str]
    if plat == "nt" and not base.suffix:
        candidates = [f"{name}.cmd", f"{name}.exe", name]
    else:
        candidates = [name]

    for cand in candidates:
        found = which(cand)
        if found:
            return found

    raise FileNotFoundError(
        f"Required executable {name!r} not found on PATH (tried: {', '.join(candidates)})."
    )


def resolve_npm(*, platform_name: str | None = None, which=shutil.which) -> str:
    """Resolve ``npm`` (``npm.cmd`` on Windows, ``npm`` on POSIX)."""
    return resolve_executable("npm", platform_name=platform_name, which=which)


def resolve_npx(*, platform_name: str | None = None, which=shutil.which) -> str:
    """Resolve ``npx`` (``npx.cmd`` on Windows, ``npx`` on POSIX)."""
    return resolve_executable("npx", platform_name=platform_name, which=which)


def resolve_optional_file(path_value: str | Path | None, *, label: str) -> Path | None:
    """Validate an explicitly configured optional path without hardcoded defaults."""
    if path_value is None or str(path_value).strip() == "":
        return None
    p = Path(path_value).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Configured {label} file does not exist: {p}")
    return p
