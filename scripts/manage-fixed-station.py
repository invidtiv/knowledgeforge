#!/usr/bin/env python3
"""Safely manage KnowledgeForge's local fixed-station allowlist."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import stat
import tempfile
import uuid
from pathlib import Path


DEFAULT_PATH = Path("~/.config/knowledgeforge/fixed-stations.json").expanduser()
REQUIRED_SCOPE = "knowledgeforge:mcp"


def uuid_value(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a UUID") from exc


def tailscale_ip(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an IP address") from exc
    if not isinstance(address, ipaddress.IPv4Address) or address not in ipaddress.ip_network(
        "100.64.0.0/10"
    ):
        raise argparse.ArgumentTypeError("must be a Tailscale CGNAT IPv4 address")
    return str(address)


def load(path: Path) -> dict:
    if not path.exists():
        return {"stations": []}
    file_stat = path.stat()
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_uid != os.geteuid():
        raise SystemExit(f"Refusing unsafe allowlist file: {path}")
    if stat.S_IMODE(file_stat.st_mode) & 0o077:
        raise SystemExit(f"Allowlist must have mode 0600: {path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Could not parse allowlist: {exc}") from exc
    if set(document) != {"stations"} or not isinstance(document["stations"], list):
        raise SystemExit("Allowlist must be an object containing only a stations array")
    return document


def save(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=".fixed-stations.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def find(document: dict, machine_id: str, app_id: str | None = None) -> dict | None:
    matches = [
        station
        for station in document["stations"]
        if station.get("machine_id") == machine_id
        and (app_id is None or station.get("app_id") == app_id)
    ]
    if len(matches) > 1:
        raise SystemExit("Multiple matching station entries; specify --app-id")
    return matches[0] if matches else None


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--file", type=Path, default=DEFAULT_PATH)
    commands = root.add_subparsers(dest="command", required=True)

    add = commands.add_parser("add", help="Add a newly enrolled station")
    add.add_argument("--machine-id", required=True, type=uuid_value)
    add.add_argument("--app-id", required=True, type=uuid_value)
    add.add_argument("--tailscale-ip", required=True, type=tailscale_ip)
    add.add_argument("--label", default="", help="Human-readable station label")

    for name in ("disable", "enable", "remove"):
        command = commands.add_parser(name)
        command.add_argument("--machine-id", required=True, type=uuid_value)
        command.add_argument("--app-id", type=uuid_value)

    commands.add_parser("list", help="Print non-secret registration state")
    return root


def main() -> None:
    args = parser().parse_args()
    path = args.file.expanduser().resolve()
    document = load(path)

    if args.command == "list":
        print(json.dumps(document, indent=2, sort_keys=True))
        return

    station = find(document, args.machine_id, getattr(args, "app_id", None))
    if args.command == "add":
        if station:
            raise SystemExit("Station identity already exists; remove it before re-adding")
        document["stations"].append(
            {
                "app_id": args.app_id,
                "enabled": True,
                "label": args.label,
                "machine_id": args.machine_id,
                "scopes": [REQUIRED_SCOPE],
                "tailscale_ips": [args.tailscale_ip],
            }
        )
    else:
        if not station:
            raise SystemExit("Station identity was not found")
        if args.command == "remove":
            document["stations"].remove(station)
        else:
            station["enabled"] = args.command == "enable"

    save(path, document)
    print(f"{args.command}: {args.machine_id} in {path}")


if __name__ == "__main__":
    main()
