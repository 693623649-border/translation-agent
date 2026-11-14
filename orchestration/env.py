"""Shared, non-executing ``.env`` loading for entrypoints and plugins."""

from __future__ import annotations

import os
import re
from pathlib import Path


_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_LOADED_PROJECT_ENVS: set[Path] = set()


def load_env_file(path: str | Path) -> None:
    """Load simple ``KEY=VALUE`` entries without evaluating shell syntax.

    Existing process variables always win. Blank lines, comments, malformed
    keys, and files without ``=`` are ignored. A UTF-8 BOM and an optional
    ``export`` prefix are accepted so every prior caller keeps its input shape.
    """

    env_path = Path(path).expanduser()
    if not env_path.is_file():
        return
    try:
        text = env_path.read_text(encoding="utf-8-sig")
    except OSError:
        return
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY.fullmatch(key) or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[key] = value


def load_project_env(project_root: str | Path) -> None:
    """Load ``<project_root>/.env`` once per resolved path in this process."""

    root = Path(project_root).expanduser().resolve()
    path = root / ".env"
    if path in _LOADED_PROJECT_ENVS or not path.is_file():
        return
    load_env_file(path)
    _LOADED_PROJECT_ENVS.add(path)
