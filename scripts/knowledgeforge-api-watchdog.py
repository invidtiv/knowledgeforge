#!/usr/bin/env python3
"""Check KnowledgeForge health and rate-limit watchdog journal messages."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.error import URLError
from urllib.request import build_opener, ProxyHandler

API_HEALTH = "http://127.0.0.1:8742/api/v1/health"
REPEAT_SECONDS = 3600


def check_health(url):
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(url, timeout=3) as response:
            payload = json.load(response)
    except (OSError, URLError, ValueError):
        return "unavailable", "KnowledgeForge API health unavailable or invalid"

    status = payload.get("status") if isinstance(payload, dict) else None
    if status == "ok":
        return "ok", "KnowledgeForge API health ok"
    if status == "warming":
        uptime = payload.get("uptime_seconds")
        if isinstance(uptime, (int, float)) and 0 <= uptime < 600:
            return "warming", "KnowledgeForge API health warming"
        return "unavailable", "KnowledgeForge API warm-up exceeded its health deadline"
    if status != "degraded":
        return "unavailable", "KnowledgeForge API health returned an unexpected status"

    reasons = [
        f"{name} parity" for name, details in payload.get("collection_parity", {}).items()
        if details.get("drift_fraction", 0) > 0.01
    ] + [
        f"{name} vector ({', '.join(sorted(details['failing_projects']))})"
        if details.get("failing_projects") else f"{name} vector"
        for name, details in payload.get("vector_self_test", {}).items()
        if details.get("status") == "error"
    ]
    detail = ", ".join(sorted(reasons)) or "index health check failed"
    return "degraded", f"KnowledgeForge API health degraded: {detail}"


def journal_health(path, status, message):
    if status == "warming":
        return
    try:
        previous = json.loads(path.read_text())
    except (OSError, ValueError):
        previous = {}
    now = time.time()
    changed = previous.get("message") != message
    elapsed = now - previous.get("time", 0)
    if status == "ok":
        if previous.get("status") not in (None, "ok"):
            subprocess.run(["logger", "-t", "knowledgeforge-mcp-watchdog", message], check=True)
        path.unlink(missing_ok=True)
    elif changed or elapsed >= REPEAT_SECONDS:
        subprocess.run(["logger", "-t", "knowledgeforge-mcp-watchdog", message], check=True)
        path.write_text(json.dumps({"status": status, "message": message, "time": now}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Print health status without restarting or logging")
    parser.add_argument("--url", default=API_HEALTH)
    args = parser.parse_args()
    if args.check:
        status, message = check_health(args.url)
        print(message)
        return 0 if status in {"ok", "warming"} else 1

    service = "knowledgeforge-api.service"
    if subprocess.run(["systemctl", "--user", "is-active", "--quiet", service]).returncode:
        # A healthy but degraded running API must never be restarted.
        subprocess.run(["systemctl", "--user", "start", "--no-block", service], check=False)
    status, message = check_health(args.url)
    state = Path(os.environ["XDG_RUNTIME_DIR"]) / "knowledgeforge-api-watchdog.json"
    journal_health(state, status, message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
