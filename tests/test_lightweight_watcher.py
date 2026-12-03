from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.interfaces.watcher_lightweight import LightweightWatcher


def test_ignore_patterns_match_components_and_project_relative_prefixes(tmp_path):
    project = tmp_path / "bsbuilds"
    config = KnowledgeForgeConfig(
        data_dir=str(tmp_path / "data"),
        project_paths=[{"name": "bsbuilds", "path": str(project)}],
        project_ingest_overrides={"bsbuilds": {"ignore_patterns": ["generated/output"]}},
    )
    watcher = LightweightWatcher(config)
    assert not watcher._should_ignore(str(project / "app.py"))
    assert not watcher._should_ignore(str(project / "other" / "generated/output/app.py"))
    assert watcher._should_ignore(str(project / ".cache/x.json"))
    assert watcher._should_ignore(str(project / "node_modules/x.js"))
    assert watcher._should_ignore(str(project / "generated/output/app.py"))
