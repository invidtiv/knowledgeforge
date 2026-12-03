#!/usr/bin/env python3
"""Check KnowledgeForge health and rate-limit watchdog journal messages."""
import argparse
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from urllib.error import URLError
from urllib.request import build_opener, ProxyHandler, Request, urlopen

API_HEALTH = "http://127.0.0.1:8742/api/v1/health"
REPEAT_SECONDS = 3600
ALERT_REPEAT_SECONDS = 6 * 3600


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


def send_telegram(message):
    from knowledgeforge.auth.config import AuthGatewayConfig

    config = AuthGatewayConfig().load_telegram_token()
    if not config.telegram_bot_token or not config.telegram_owner_chat_id.strip():
        raise ValueError("Missing gateway Telegram configuration")
    request = Request(
        f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage",
        data=json.dumps({"chat_id": config.telegram_owner_chat_id, "text": message}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=5) as response:
        if not json.load(response).get("ok"):
            raise RuntimeError("Telegram did not accept the alert")


def alert_health(path, status, message):
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        state = {}

    unavailable = state.get("unavailable", 0) + 1 if status == "unavailable" else 0
    state["unavailable"] = unavailable
    previous = state.get("status", "ok")
    if status != "warming" and (status != "unavailable" or unavailable >= 2):
        now = time.time()
        changed = status != previous
        repeat = status != "ok" and now - state.get("time", 0) >= ALERT_REPEAT_SECONDS
        if changed or repeat:
            text = f"KnowledgeForge health {status} on {socket.gethostname()}"
            if status == "degraded":
                details = message.removeprefix("KnowledgeForge API health degraded: ")
                details = re.sub(r"[^A-Za-z0-9 _.,()-]", "_", details)[:320]
                text += f"\n{details}"
            try:
                send_telegram(text)
            except Exception:
                # The request URL contains the credential. Never log the exception.
                if not state.get("send_failed"):
                    print("KnowledgeForge Telegram health alert could not be sent", flush=True)
                state["send_failed"] = True
            else:
                state["send_failed"] = False
            state.update(status=status, time=now)

    path.write_text(json.dumps(state))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Print health status without restarting or logging")
    parser.add_argument("--url", default=API_HEALTH)
    mode.add_argument("--notify-enabled", action="store_true", help="Send the one-time installation message")
    args = parser.parse_args()
    if args.notify_enabled:
        try:
            send_telegram(f"KnowledgeForge health alerts enabled on {socket.gethostname()}")
        except Exception:
            print("KnowledgeForge Telegram enablement message could not be sent")
            return 1
        return 0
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
    alert_health(state.with_name("knowledgeforge-telegram-health.json"), status, message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
