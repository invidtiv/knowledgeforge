from __future__ import annotations

import asyncio
import socket

import pytest

from scripts.auth_gateway_unix_bridge import _serve


def test_bridge_replaces_existing_unix_socket(tmp_path) -> None:
    socket_path = tmp_path / "bridge.sock"
    existing = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        existing.bind(str(socket_path))
    finally:
        existing.close()

    async def run_server() -> None:
        task = asyncio.create_task(
            _serve(socket_path, 0o660, "127.0.0.1", 9)
        )
        try:
            for _ in range(100):
                if socket_path.exists():
                    break
                await asyncio.sleep(0.01)
            assert socket_path.exists()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run_server())


def test_bridge_rejects_existing_non_socket(tmp_path) -> None:
    socket_path = tmp_path / "bridge.sock"
    socket_path.write_text("not a socket", encoding="utf-8")

    async def run_server() -> None:
        with pytest.raises(RuntimeError, match="is not a socket"):
            await _serve(socket_path, 0o660, "127.0.0.1", 9)

    asyncio.run(run_server())
