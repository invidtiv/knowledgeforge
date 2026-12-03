#!/usr/bin/env python3
"""Bridge a Unix socket to the local KnowledgeForge auth gateway TCP port."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import stat
from pathlib import Path


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, BrokenPipeError):
        pass
    finally:
        writer.close()


async def _handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    target_host: str,
    target_port: int,
) -> None:
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(
            target_host,
            target_port,
        )
    except OSError:
        client_writer.close()
        await client_writer.wait_closed()
        return

    await asyncio.gather(
        _pipe(client_reader, upstream_writer),
        _pipe(upstream_reader, client_writer),
        return_exceptions=True,
    )
    await client_writer.wait_closed()
    await upstream_writer.wait_closed()


async def _serve(socket_path: Path, socket_mode: int, target_host: str, target_port: int) -> None:
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists():
        mode = socket_path.stat().st_mode
        if not stat.S_ISSOCK(mode):
            raise RuntimeError(f"{socket_path} exists and is not a socket")
        socket_path.unlink()

    server = await asyncio.start_unix_server(
        lambda reader, writer: _handle_client(reader, writer, target_host, target_port),
        path=str(socket_path),
    )
    os.chmod(socket_path, socket_mode)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async with server:
        await stop.wait()
        server.close()
        await server.wait_closed()

    if socket_path.exists() and stat.S_ISSOCK(socket_path.stat().st_mode):
        socket_path.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--socket",
        default="/home/bsdev/knowledgeforge/run/npm-auth-gateway.sock",
        help="Unix socket path exposed to the Docker bridge container.",
    )
    parser.add_argument("--socket-mode", default="660", help="Octal socket file mode.")
    parser.add_argument("--target-host", default="127.0.0.1")
    parser.add_argument("--target-port", type=int, default=8744)
    args = parser.parse_args()

    asyncio.run(
        _serve(
            socket_path=Path(args.socket),
            socket_mode=int(args.socket_mode, 8),
            target_host=args.target_host,
            target_port=args.target_port,
        )
    )


if __name__ == "__main__":
    main()
