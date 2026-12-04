"""Shared project-relative ignore rules for scanning and watching."""
import os
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path


def should_ignore_project_path(path: Path, root: Path, patterns: list[str]) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError:
        relative = path

    relative_text = str(relative).replace(os.sep, "/")
    components = set(relative.parts)
    for pattern in patterns:
        normalized = str(pattern).strip().replace("\\", "/").strip("/")
        if not normalized:
            continue
        if "/" in normalized:
            if relative_text == normalized or relative_text.startswith(f"{normalized}/"):
                return True
        elif normalized == path.name or normalized in components:
            return True
    return False


def is_excluded_code_test(path: Path, root: Path, patterns: list[str]) -> bool:
    directories = path.relative_to(root).parts[:-1]
    return any(
        fnmatchcase(path.name, pattern)
        or any(fnmatchcase(directory, pattern) for directory in directories)
        or ("/" in pattern and f"/{pattern}/" in f"/{'/'.join(directories)}/")
        for pattern in patterns
    )


def is_tracked_project_file(path: Path, root: Path) -> bool:
    """Check a single watcher path against the project's Git index, if any."""
    if not (root / ".git").exists():
        return True
    relative = path.relative_to(root)
    tracked = subprocess.check_output(
        ["git", "-C", str(root), "--literal-pathspecs", "ls-files", "-z", "--cached", "--", str(relative)]
    )
    return os.fsencode(relative) in tracked.split(b"\0")
