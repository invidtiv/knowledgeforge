import importlib.util
from pathlib import Path
from unittest.mock import Mock


def test_watchdog_logs_one_degraded_message_then_recovery(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts/knowledgeforge-api-watchdog.py"
    spec = importlib.util.spec_from_file_location("watchdog", script)
    watchdog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watchdog)
    logger = Mock()
    monkeypatch.setattr(watchdog.subprocess, "run", logger)
    clock = Mock(side_effect=[0, 120, 240, 3600, 3720])
    monkeypatch.setattr(watchdog.time, "time", clock)
    state = tmp_path / "watchdog.json"
    detail = "KnowledgeForge API health degraded: memory_cards parity"
    for _ in range(3):
        watchdog.journal_health(state, "degraded", detail)
    assert logger.call_count == 1
    watchdog.journal_health(state, "degraded", detail)
    assert logger.call_count == 2
    watchdog.journal_health(state, "ok", "KnowledgeForge API health ok")
    assert logger.call_count == 3
    assert logger.call_args.args[0][-1] == "KnowledgeForge API health ok"
    assert not state.exists()


def test_watchdog_warming_is_quiet_until_deadline(tmp_path, monkeypatch):
    import io

    script = Path(__file__).resolve().parents[1] / "scripts/knowledgeforge-api-watchdog.py"
    spec = importlib.util.spec_from_file_location("watchdog", script)
    watchdog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watchdog)
    logger = Mock()
    monkeypatch.setattr(watchdog.subprocess, "run", logger)
    opener = Mock()
    monkeypatch.setattr(watchdog, "build_opener", lambda *_: opener)
    opener.open.return_value = io.StringIO('{"status":"warming","uptime_seconds":5}')
    state = tmp_path / "watchdog.json"
    assert watchdog.check_health("http://127.0.0.1") == ("warming", "KnowledgeForge API health warming")
    watchdog.journal_health(state, "warming", "KnowledgeForge API health warming")
    assert not state.exists()
    logger.assert_not_called()
    opener.open.return_value = io.StringIO('{"status":"warming","uptime_seconds":600}')
    assert watchdog.check_health("http://127.0.0.1")[0] == "unavailable"
