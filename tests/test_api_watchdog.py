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


def test_scratch_health_alerts_cover_transitions_and_repeat(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    from threading import Thread

    script = Path(__file__).resolve().parents[1] / "scripts/knowledgeforge-api-watchdog.py"
    spec = importlib.util.spec_from_file_location("watchdog", script)
    watchdog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watchdog)
    payload = {"status": "ok"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, *_):
            pass

    clock = [0]
    sender = Mock()
    monkeypatch.setattr(watchdog.time, "time", lambda: clock[0])
    monkeypatch.setattr(watchdog.socket, "gethostname", lambda: "scratch")
    monkeypatch.setattr(watchdog, "send_telegram", sender)
    state = tmp_path / "alerts.json"

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def sample(now, **health):
            clock[0] = now
            payload.clear()
            payload.update(health)
            watchdog.alert_health(state, *watchdog.check_health(
                f"http://127.0.0.1:{server.server_port}/health"
            ))

        degraded = {"status": "degraded", "query": "not for Telegram", "note": "also private",
                    "vector_self_test": {"codebase": {"status": "error",
                                                     "failing_projects": ["remote-play", "fill-map"]}}}
        try:
            sample(0, status="ok")
            sample(60, status="warming", uptime_seconds=5)
            sender.assert_not_called()
            sample(120, **degraded)
            sample(240, **degraded)
            sample(21719, **degraded)
            assert sender.call_count == 1
            sample(21720, **degraded)
            sample(21840, status="ok")
            sample(21960, status="bad")
            sample(22080, status="warming", uptime_seconds=5)
            sample(22200, status="bad")
            assert sender.call_count == 3
            sample(22320, status="bad")
            sample(22440, status="ok")
        finally:
            server.shutdown()
            thread.join()

    messages = [call.args[0] for call in sender.call_args_list]
    assert messages == [
        "KnowledgeForge health degraded on scratch\ncodebase vector (fill-map, remote-play)",
        "KnowledgeForge health degraded on scratch\ncodebase vector (fill-map, remote-play)",
        "KnowledgeForge health ok on scratch",
        "KnowledgeForge health unavailable on scratch",
        "KnowledgeForge health ok on scratch",
    ]
    print("Stubbed Telegram messages:", json.dumps(messages))


def test_telegram_failure_is_logged_once_and_does_not_raise(tmp_path, monkeypatch, capsys):
    script = Path(__file__).resolve().parents[1] / "scripts/knowledgeforge-api-watchdog.py"
    spec = importlib.util.spec_from_file_location("watchdog", script)
    watchdog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watchdog)
    sender = Mock(side_effect=RuntimeError("sensitive exception"))
    monkeypatch.setattr(watchdog, "send_telegram", sender)
    monkeypatch.setattr(watchdog.time, "time", Mock(side_effect=[0, 60, 21600]))
    state = tmp_path / "alerts.json"
    detail = "KnowledgeForge API health degraded: codebase vector"

    for _ in range(3):
        watchdog.alert_health(state, "degraded", detail)

    assert sender.call_count == 2
    output = capsys.readouterr().out
    assert output == "KnowledgeForge Telegram health alert could not be sent\n"
