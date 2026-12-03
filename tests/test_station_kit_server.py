from __future__ import annotations

import hashlib
import io
import json
import tarfile
import threading
import urllib.error
import urllib.request
import zipfile
from http.server import HTTPServer
from pathlib import Path

import pytest

from knowledgeforge.station_kit_server import (
    BUNDLE_FILES,
    KIT_ROOT,
    RequestLimiter,
    build_assets,
    handler_factory,
    validate_tailscale_bind,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_bind_requires_literal_tailscale_ipv4() -> None:
    assert validate_tailscale_bind("100.115.155.120") == "100.115.155.120"
    for invalid in ("0.0.0.0", "127.0.0.1", "192.0.2.10", "::", "server.test"):
        with pytest.raises(ValueError):
            validate_tailscale_bind(invalid)


def test_bundles_are_deterministic_and_contain_only_allowlisted_files() -> None:
    first = build_assets(REPO_ROOT)
    second = build_assets(REPO_ROOT)
    tar_body = first["/knowledgeforge-station-kit.tar.gz"].body
    zip_body = first["/knowledgeforge-station-kit.zip"].body
    assert tar_body == second["/knowledgeforge-station-kit.tar.gz"].body
    assert zip_body == second["/knowledgeforge-station-kit.zip"].body

    expected = {f"{KIT_ROOT}/{name}" for name in BUNDLE_FILES}
    with tarfile.open(fileobj=io.BytesIO(tar_body), mode="r:gz") as archive:
        assert {member.name for member in archive.getmembers()} == expected
        assert all(member.isfile() for member in archive.getmembers())
    with zipfile.ZipFile(io.BytesIO(zip_body)) as archive:
        assert set(archive.namelist()) == expected

    manifest = json.loads(first["/manifest.json"].body)
    assert {item["path"] for item in manifest["files"]} == set(BUNDLE_FILES)
    assert manifest["artifacts"]["knowledgeforge-station-kit.tar.gz"]["sha256"] == (
        hashlib.sha256(tar_body).hexdigest()
    )
    assert manifest["artifacts"]["knowledgeforge-station-kit.zip"]["sha256"] == (
        hashlib.sha256(zip_body).hexdigest()
    )
    assert "private key" in manifest["security"]


def test_http_surface_is_read_only_whitelisted_and_hardened() -> None:
    assets = build_assets(REPO_ROOT)
    server = HTTPServer(("127.0.0.1", 0), handler_factory(assets))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urllib.request.urlopen(f"{base}/healthz") as response:
            assert response.status == 200
            assert json.load(response) == {"status": "ok"}
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.headers["X-Frame-Options"] == "DENY"

        request = urllib.request.Request(
            f"{base}/knowledgeforge-station-kit.tar.gz",
            method="HEAD",
        )
        with urllib.request.urlopen(request) as response:
            assert response.status == 200
            assert int(response.headers["Content-Length"]) == len(
                assets["/knowledgeforge-station-kit.tar.gz"].body
            )
            assert response.read() == b""

        for path in ("/../pyproject.toml", "/%2e%2e/pyproject.toml", "/manifest.json?x=1"):
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(f"{base}{path}")
            assert error.value.code == 404

        post = urllib.request.Request(f"{base}/healthz", method="POST", data=b"x")
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(post)
        assert error.value.code == 405
        assert error.value.headers["Allow"] == "GET, HEAD"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_rate_limiter_has_a_bounded_rolling_window() -> None:
    limiter = RequestLimiter(maximum=2, window_seconds=10)
    assert limiter.allow("100.100.1.1", now=0)
    assert limiter.allow("100.100.1.1", now=1)
    assert not limiter.allow("100.100.1.1", now=2)
    assert limiter.allow("100.100.1.2", now=2)
    assert limiter.allow("100.100.1.1", now=11)
