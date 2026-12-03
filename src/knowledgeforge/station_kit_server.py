"""Tailscale-only HTTP distribution server for the remote station kit."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import ipaddress
import json
import logging
import os
import tarfile
import threading
import time
import zipfile
from collections import defaultdict, deque
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit


logger = logging.getLogger(__name__)

KIT_ROOT = "knowledgeforge-station-kit"
BUNDLE_FILES = (
    "scripts/install-fixed-station.sh",
    "scripts/install-fixed-station.ps1",
    "scripts/install-remote-client.sh",
    "scripts/install-remote-client.ps1",
    "remote/station-oauth-client.mjs",
    "remote/knowledgeforge-mcp-fixed-station.in",
    "remote/skills/knowledgeforge-remote/SKILL.md",
    "remote/skills/knowledgeforge-remote/agents/openai.yaml",
    "remote/skills/kfreport-mcp/SKILL.md",
    "remote/skills/kfreport-mcp/agents/openai.yaml",
    "docs/fixed-station-oauth.md",
    "docs/remote-mcp-client-configs.md",
    "docs/station-kit-download-server.md",
)
EXECUTABLE_FILES = {
    "scripts/install-fixed-station.sh",
    "scripts/install-remote-client.sh",
    "remote/station-oauth-client.mjs",
    "remote/knowledgeforge-mcp-fixed-station.in",
}
MAX_BUNDLE_SOURCE_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class Asset:
    body: bytes
    content_type: str
    filename: str | None = None


class RequestLimiter:
    """Small in-memory per-peer rolling-window limiter."""

    def __init__(self, maximum: int = 60, window_seconds: float = 60.0) -> None:
        self.maximum = maximum
        self.window_seconds = window_seconds
        self._requests: defaultdict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, peer_ip: str, now: float | None = None) -> bool:
        timestamp = time.monotonic() if now is None else now
        cutoff = timestamp - self.window_seconds
        with self._lock:
            requests = self._requests[peer_ip]
            while requests and requests[0] <= cutoff:
                requests.popleft()
            if len(requests) >= self.maximum:
                return False
            requests.append(timestamp)
            return True


def validate_tailscale_bind(host: str) -> str:
    """Require an explicit Tailscale CGNAT IPv4 bind address."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError("distribution host must be a literal IP address") from exc
    tailnet_ipv4 = ipaddress.ip_network("100.64.0.0/10")
    if not isinstance(address, ipaddress.IPv4Address) or address not in tailnet_ipv4:
        raise ValueError("distribution host must be a Tailscale CGNAT IPv4 address")
    return str(address)


def _source_files(repo_root: Path) -> dict[str, tuple[bytes, int]]:
    resolved_root = repo_root.resolve(strict=True)
    sources: dict[str, tuple[bytes, int]] = {}
    total_size = 0
    for relative_name in BUNDLE_FILES:
        candidate = resolved_root / relative_name
        if candidate.is_symlink():
            raise ValueError(f"unsafe station-kit source: {relative_name}")
        path = candidate.resolve(strict=True)
        if not path.is_relative_to(resolved_root) or not path.is_file():
            raise ValueError(f"unsafe station-kit source: {relative_name}")
        body = path.read_bytes()
        total_size += len(body)
        if total_size > MAX_BUNDLE_SOURCE_BYTES:
            raise ValueError("station-kit source exceeds the size limit")
        mode = 0o755 if relative_name in EXECUTABLE_FILES else 0o644
        sources[relative_name] = (body, mode)
    return sources


def _tar_gz(sources: dict[str, tuple[bytes, int]]) -> bytes:
    result = io.BytesIO()
    with gzip.GzipFile(fileobj=result, mode="wb", mtime=0, filename="") as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            for relative_name in sorted(sources):
                body, mode = sources[relative_name]
                info = tarfile.TarInfo(f"{KIT_ROOT}/{relative_name}")
                info.size = len(body)
                info.mode = mode
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                archive.addfile(info, io.BytesIO(body))
    return result.getvalue()


def _zip(sources: dict[str, tuple[bytes, int]]) -> bytes:
    result = io.BytesIO()
    with zipfile.ZipFile(result, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative_name in sorted(sources):
            body, mode = sources[relative_name]
            info = zipfile.ZipInfo(
                filename=f"{KIT_ROOT}/{relative_name}",
                date_time=(1980, 1, 1, 0, 0, 0),
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = mode << 16
            archive.writestr(info, body)
    return result.getvalue()


def build_assets(repo_root: Path) -> dict[str, Asset]:
    """Build immutable, deterministic station-kit assets in memory."""
    sources = _source_files(repo_root)
    tar_name = "knowledgeforge-station-kit.tar.gz"
    zip_name = "knowledgeforge-station-kit.zip"
    tar_body = _tar_gz(sources)
    zip_body = _zip(sources)
    tar_sha = hashlib.sha256(tar_body).hexdigest()
    zip_sha = hashlib.sha256(zip_body).hexdigest()
    files = [
        {
            "path": relative_name,
            "bytes": len(body),
            "mode": f"{mode:04o}",
            "sha256": hashlib.sha256(body).hexdigest(),
        }
        for relative_name, (body, mode) in sorted(sources.items())
    ]
    manifest = {
        "kit": KIT_ROOT,
        "artifacts": {
            tar_name: {"bytes": len(tar_body), "sha256": tar_sha},
            zip_name: {"bytes": len(zip_body), "sha256": zip_sha},
        },
        "files": files,
        "security": (
            "Bundle contains no enrollment token, access token, shared secret, "
            "private key, or environment file."
        ),
    }
    index = {
        "service": "KnowledgeForge station-kit distribution",
        "tailnet_only": True,
        "downloads": [
            f"/{tar_name}",
            f"/{tar_name}.sha256",
            f"/{zip_name}",
            f"/{zip_name}.sha256",
            "/manifest.json",
        ],
    }
    return {
        "/": Asset(_json_bytes(index), "application/json; charset=utf-8"),
        "/healthz": Asset(b'{"status":"ok"}\n', "application/json; charset=utf-8"),
        "/manifest.json": Asset(_json_bytes(manifest), "application/json; charset=utf-8"),
        f"/{tar_name}": Asset(tar_body, "application/gzip", tar_name),
        f"/{tar_name}.sha256": Asset(
            f"{tar_sha}  {tar_name}\n".encode(),
            "text/plain; charset=utf-8",
            f"{tar_name}.sha256",
        ),
        f"/{zip_name}": Asset(zip_body, "application/zip", zip_name),
        f"/{zip_name}.sha256": Asset(
            f"{zip_sha}  {zip_name}\n".encode(),
            "text/plain; charset=utf-8",
            f"{zip_name}.sha256",
        ),
    }


def _json_bytes(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def handler_factory(
    assets: dict[str, Asset],
    limiter: RequestLimiter | None = None,
) -> type[BaseHTTPRequestHandler]:
    request_limiter = limiter or RequestLimiter()

    class StationKitHandler(BaseHTTPRequestHandler):
        server_version = "KnowledgeForgeKit/1"
        sys_version = ""

        def do_GET(self) -> None:  # noqa: N802
            self._serve(include_body=True)

        def do_HEAD(self) -> None:  # noqa: N802
            self._serve(include_body=False)

        def do_POST(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def do_PUT(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def do_PATCH(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def do_DELETE(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def do_TRACE(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def do_CONNECT(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def _serve(self, *, include_body: bool) -> None:
            peer_ip = self.client_address[0]
            if not request_limiter.allow(peer_ip):
                self._error(HTTPStatus.TOO_MANY_REQUESTS, b'{"error":"rate_limited"}\n')
                return
            parsed = urlsplit(self.path)
            if parsed.query or parsed.fragment:
                self._error(HTTPStatus.NOT_FOUND, b'{"error":"not_found"}\n')
                return
            asset = assets.get(parsed.path)
            if asset is None:
                self._error(HTTPStatus.NOT_FOUND, b'{"error":"not_found"}\n')
                return
            self.send_response(HTTPStatus.OK)
            self._security_headers()
            self.send_header("Content-Type", asset.content_type)
            self.send_header("Content-Length", str(len(asset.body)))
            self.send_header("Cache-Control", "no-store")
            if asset.filename:
                self.send_header("Content-Disposition", f'attachment; filename="{asset.filename}"')
            self.end_headers()
            if include_body:
                self.wfile.write(asset.body)

        def _method_not_allowed(self) -> None:
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self._security_headers()
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            body = b'{"error":"method_not_allowed"}\n'
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status: HTTPStatus, body: bytes) -> None:
            self.send_response(status)
            self._security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if status == HTTPStatus.TOO_MANY_REQUESTS:
                self.send_header("Retry-After", "60")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")

        def log_message(self, message_format: str, *args: object) -> None:
            logger.info("peer=%s %s", self.client_address[0], message_format % args)

    return StationKitHandler


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--host",
        default=os.environ.get("KNOWLEDGEFORGE_DISTRIBUTION_HOST", "100.115.155.120"),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("KNOWLEDGEFORGE_DISTRIBUTION_PORT", "8750")),
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    host = validate_tailscale_bind(args.host)
    if not 1024 <= args.port <= 65535:
        raise SystemExit("distribution port must be between 1024 and 65535")
    assets = build_assets(args.repo_root)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    server = HTTPServer((host, args.port), handler_factory(assets))
    logger.info("station-kit server listening on http://%s:%d", host, args.port)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
