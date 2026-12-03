"""Shared project alias metadata rules for offline migration."""
PROJECT_FIELDS = ("project", "project_name", "frontmatter_project")
NORMALIZED_FIELDS = ("project_normalized", "project_norm")


def alias_metadata_updates(metadata: dict, aliases: dict[str, str]) -> dict[str, str]:
    updates = {}
    for field in PROJECT_FIELDS:
        if project := metadata.get(field):
            canonical = aliases.get(project.strip().casefold())
            if canonical and canonical != project:
                updates[field] = canonical
    primary = next((metadata.get(field) for field in (*NORMALIZED_FIELDS, "project_name",
                                                      "project", "frontmatter_project")
                    if metadata.get(field)), "")
    if canonical := aliases.get(primary.strip().casefold()):
        for field in NORMALIZED_FIELDS:
            normalized = canonical.casefold()
            if metadata.get(field) != normalized:
                updates[field] = normalized
    return updates
