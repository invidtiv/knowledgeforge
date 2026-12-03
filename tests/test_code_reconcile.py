import subprocess
from time import monotonic
from unittest.mock import Mock, patch

import pytest

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.ingestion.code_reconcile import reconcile_project
from knowledgeforge.interfaces.watcher_lightweight import LightweightWatcher
from knowledgeforge.maintenance.vector_repair import inspect_vectors


def test_code_reconcile_preserves_existing_version_on_failures(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    path = root / "app.py"
    path.write_text("def previous(): return 1\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "app.py"], check=True)
    project = {"name": "fixture", "path": str(root)}
    config = KnowledgeForgeConfig(data_dir=str(tmp_path / "data"), documents_enabled=False,
                                  project_paths=[project], query_log_enabled=False)
    engine = KnowledgeForgeEngine(config, reconcile_on_startup=False)
    engine._embed_code_chunks = Mock(side_effect=lambda texts: [[1.0, 0.0] for _ in texts])
    collection = config.code_collection

    def run():
        return reconcile_project(engine, project, max_files=2, deadline=monotonic() + 10)

    def verify():
        assert engine.get_index_parity()[collection]["drift_fraction"] == 0
        assert not inspect_vectors(engine.store, [collection])[collection]["missing"]

    first = run()
    assert first["written"] > 0
    before = engine.store.get(collection, where={"file_path": str(path)})
    verify()
    engine._embed_code_chunks.reset_mock()
    with patch.object(engine.store, "add", wraps=engine.store.add) as add:
        assert run()["handled"] == 0
        add.assert_not_called()
    engine._embed_code_chunks.assert_not_called()

    path.write_text("def replacement(): return 2\n")
    with patch.object(engine, "_embed_code_chunks", side_effect=RuntimeError("provider")):
        with pytest.raises(RuntimeError, match="provider"):
            run()
    assert engine.store.get(collection, where={"file_path": str(path)})["ids"] == before["ids"]
    verify()

    with patch.object(engine.keyword_index, "upsert_chunks", side_effect=RuntimeError("keyword write")):
        with pytest.raises(RuntimeError, match="keyword write"):
            run()
    assert engine.store.get(collection, where={"file_path": str(path)})["ids"] == before["ids"]
    verify()

    delete = engine.store.delete

    def delete_then_fail(name, ids=None, where=None):
        delete(name, ids=ids, where=where)
        if set(ids or []) == set(before["ids"]):
            raise RuntimeError("vector retirement")

    with patch.object(engine.store, "delete", side_effect=delete_then_fail):
        with pytest.raises(RuntimeError, match="vector retirement"):
            run()
    assert set(engine.store.get(collection, where={"file_path": str(path)})["ids"]) == set(before["ids"])
    verify()

    assert run()["written"] > 0
    assert run()["handled"] == 0
    verify()
    subprocess.run(["git", "-C", str(root), "rm", "--cached", "-f", "app.py"], check=True)
    assert run()["removed"] == 1
    assert not engine.store.get(collection, where={"file_path": str(path)})["ids"]
    verify()
    subprocess.run(["git", "-C", str(root), "add", "app.py"], check=True)
    assert run()["written"] > 0
    config.ignore_patterns.append("app.py")
    assert run()["removed"] == 1
    verify()



def test_watcher_does_not_ingest_untracked_code(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / "untracked.py"
    path.write_text("print('not tracked')\n")
    config = KnowledgeForgeConfig(data_dir=str(tmp_path / "data"),
                                  project_paths=[{"name": "fixture", "path": str(tmp_path)}])
    watcher = LightweightWatcher(config)
    watcher._session.post = Mock()
    assert watcher._index_file(str(path))
    watcher._session.post.assert_not_called()


def test_daily_queue_rotates_projects_and_leaves_completed_sweep_idle(tmp_path):
    from types import SimpleNamespace
    from knowledgeforge.ingest_queue import read_last_chunk_ingest, reconcile_code_queue

    projects = [{"name": f"p{i}", "path": str(tmp_path / str(i))} for i in range(3)]
    config = KnowledgeForgeConfig(data_dir=str(tmp_path), project_paths=projects, queue_max_files_per_run=2)
    engine = SimpleNamespace(config=config, query_log=None)
    visits = []

    def step(engine, project, **kwargs):
        name = project["name"]
        done = name != "p0" or name in visits
        visits.append(name)
        return {"done": done, "handled": 2, "written": 0, "removed": 0}

    with patch("knowledgeforge.ingestion.code_reconcile.reconcile_project", side_effect=step):
        for _ in range(3):
            assert reconcile_code_queue(engine)["status"] == "partial"
        assert reconcile_code_queue(engine)["status"] == "ok"
        assert reconcile_code_queue(engine)["status"] == "idle"

    assert visits == ["p0", "p1", "p2", "p0"]
    assert read_last_chunk_ingest(config) is not None


def test_scanner_and_watcher_share_configurable_test_exclusions(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scripts = ["worker.py", "test_queue.py", "worker_test.py", "conftest.py", "test/probe.ts",
               "tests/probe.py", "__tests__/probe.jsx", "dispatch.test.tsx", "dispatch.spec.js",
               "controller_test.go", "contest/probe.py"]
    for script in scripts:
        path = tmp_path / script
        path.parent.mkdir(exist_ok=True)
        path.write_text("x")
    subprocess.run(["git", "-C", str(tmp_path), "add", "--", *scripts], check=True)

    config = KnowledgeForgeConfig(data_dir=str(tmp_path / "data"),
                                  project_paths=[{"name": "fixture", "path": str(tmp_path)}])
    engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
    engine.config = config
    watcher = LightweightWatcher(config)
    watcher._session.post = Mock()
    assert set(engine._scan_project_files(str(tmp_path), "fixture")["code"]) == {
        str(tmp_path / "worker.py"), str(tmp_path / "contest/probe.py"),
    }
    for script in scripts[1:-1]:
        assert watcher._index_file(str(tmp_path / script))
    watcher._session.post.assert_not_called()

    from knowledgeforge.config import ProjectIngestOverride
    config.project_ingest_overrides["fixture"] = ProjectIngestOverride(code_test_patterns=[])
    assert len(engine._scan_project_files(str(tmp_path), "fixture")["code"]) == len(scripts)
    assert not watcher._should_ignore(str(tmp_path / "test_queue.py"))
