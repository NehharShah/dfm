"""`dfm acp`: serve the Agent Client Protocol on stdio (issue #37).

stdout carries JSON-RPC frames and nothing else — the editor's reader would desynchronize on
a single stray byte — while everything human-facing (config errors, logs) goes to stderr.
The repository is the process's cwd (the editor spawns one agent per workspace).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Annotated

import typer

from dfm.cli.common import console
from dfm.config import ConfigError, ConfigOverrides, discover_repo_root


def acp(
    ctx: typer.Context,
    repo: Annotated[Path | None, typer.Option("--repo", help="Repository root.")] = None,
) -> None:
    """Serve the Agent Client Protocol on stdio for Zed and other ACP editors."""
    from dfm.integrations.acp.server import AcpServer

    overrides = ctx.find_root().obj
    if not isinstance(overrides, ConfigOverrides):
        overrides = None
    console.file = sys.stderr  # frames own stdout: every human message is stderr-only
    try:
        root = discover_repo_root(repo or Path.cwd())
        server = AcpServer(repo=root, overrides=overrides)
    except ConfigError as exc:
        console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(2) from exc

    async def stdin_lines():
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            yield line

    async def write(line: str) -> None:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    try:
        asyncio.run(server.serve(stdin_lines(), write))
    except KeyboardInterrupt:
        raise typer.Exit(130) from None
