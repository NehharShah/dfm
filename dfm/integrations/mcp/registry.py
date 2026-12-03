"""The opt-in MCP registry for one runtime: which configured servers are usable, started on
demand, bounded and closed with the runtime (issue #27).

Trust rules, stated once (docs/decisions/0016):
- stdio only: a config entry has a `command`, never a URL, so a remote server cannot be
  expressed at all; adding servers is user-config only, never repository config;
- servers start inside the repository's sandbox class with no network, like every other
  piece of repository-adjacent code;
- disabled (the default) or broken servers leave exactly no trace in the model's tool list;
- two failures (start or call transport) retire a server for this runtime with a recorded
  reason instead of retrying every step.
"""

from __future__ import annotations

import contextlib
from typing import Any

from dfm.config.model import MCPSettings
from dfm.execution import ExecutionEnvironment
from dfm.integrations.mcp.client import McpClient, McpError, ToolSpec
from dfm.security.sandbox import SANDBOX_EXEC, Sandbox, build_profile

MAX_FAILURES = 2


class MCPRegistry:
    def __init__(self, env: ExecutionEnvironment, settings: MCPSettings) -> None:
        self.env = env
        self.settings = settings
        self.clients: dict[str, McpClient] = {}
        self.tools: list[ToolSpec] = []
        self._failures: dict[str, int] = {}
        self._started = False
        self._stopped: dict[str, str] = {}  # server -> the reason it was retired

    # ---------------------------------------------------------------- lifecycle

    def _wrap(self) -> list[str]:
        """The same profile class repository code runs under: repository boundary, no network."""
        sandbox = Sandbox()
        if not sandbox.enabled:
            return []
        profile = build_profile(self.env, network=False, read_only_repo=False)
        return [SANDBOX_EXEC, "-p", profile.text]

    async def refresh(self) -> None:
        """Collect the tool list from every enabled, working server. First call starts
        servers; later calls only retry what has not been retired. Never raises."""
        if not self.settings.enabled or self._started:
            return
        self._started = True
        for name, cfg in sorted(self.settings.servers.items()):
            if not cfg.enabled or not cfg.command or name in self._stopped:
                continue
            client = McpClient(
                tuple(cfg.command),
                self.env,
                wrap=self._wrap(),
                timeout=float(cfg.timeout_s),
                server_name=name,
            )
            try:
                specs = await client.start()
            except (McpError, OSError) as exc:
                await self._fail(name, f"{name}: did not start ({exc})")
                with contextlib.suppress(Exception):
                    await client.close()
                continue
            self.clients[name] = client
            self.tools.extend(specs)

    async def _fail(self, name: str, reason: str) -> None:
        self._failures[name] = self._failures.get(name, 0) + 1
        if self._failures[name] >= MAX_FAILURES:
            self._stopped[name] = reason

    def tool(self, server: str, name: str) -> ToolSpec | None:
        return next((t for t in self.tools if t.server == server and t.name == name), None)

    def catalog(self) -> str:
        """What the model is offered: `server.tool [read-only|may write] - description`."""
        if not self.settings.enabled:
            return ""
        lines: list[str] = []
        for t in self.tools:
            note = "read-only" if t.read_only else "may write"
            lines.append(f"- {t.dotted} ({note}): {t.description or 'no description'}")
        return "\n".join(lines)

    def retired(self) -> dict[str, str]:
        return dict(self._stopped)

    async def call(self, spec: ToolSpec, arguments: dict[str, Any]) -> str:
        """One bounded tools/call. Transport failures retire the server after two; tool-level
        errors surface as McpError to the caller (the agent turn sees a bounded observation)."""
        client = self.clients.get(spec.server)
        if client is None:
            raise McpError(f"server {spec.server!r} is not running")
        try:
            return await client.call_tool(spec.name, arguments)
        except McpError as exc:
            text = str(exc)
            if any(s in text for s in ("did not start", "not running", "timed out")):
                await self._fail(spec.server, f"{spec.server}: {text}")
            raise

    async def close(self) -> None:
        for client in self.clients.values():
            with contextlib.suppress(Exception):
                await client.close()
        self.clients.clear()
        self.tools = []
