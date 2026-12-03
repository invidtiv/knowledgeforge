"""Shared project-relative ignore rules for scanning and watching."""
import os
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
