"""Language-server context for the agent loop (#22).

The client in `dfm.lsp.client` speaks the protocol; the provider owns it across one runtime:
which server this repository has (the adapter decides), a cache of diagnostics and workspace
symbols stamped with the content they were computed from, and what an edit does to any of
that. A collector hands the results to the context engine as provenance-tagged `lsp` items
(tool-output trust). Every failure mode — no server, a server that will not start, a request
that errors — degrades for this runtime to *no items plus a recorded reason*: the
RepoCanon/RepoKG/neighbors context builds exactly as it did before LSP was wired in.

The server process runs under the same sandbox class as repository code, always with no
network: language servers read the repository and write toolchain caches, and never need
anything else.
"""

from __future__ import annotations

import contextlib
import re
from typing import Any

from dfm.execution import ExecutionEnvironment
from dfm.lsp import LspClient, LspError
from dfm.provenance import PRIORITY, ContextItem
from dfm.security.sandbox import SANDBOX_EXEC, Sandbox, build_profile
from dfm.tools.git.state import file_hash
from dfm.tools.languages import LspServerSpec
from dfm.tools.results import Diagnostic

# What one step is willing to spend on a language server before it runs without them, and how
# many failures end the attempt for this runtime (`note()` then says why, verbatim).
REQUEST_TIMEOUT = 10.0
DIAGNOSTIC_WAIT = 5.0
MAX_FAILURES = 2
MAX_FOCUS_FILES = 6
MAX_DIAGNOSTIC_ITEMS = 8
MAX_SYMBOL_QUERIES = 4
MAX_SYMBOL_RESULTS = 6

# What the request might name that a symbol server could resolve: `dotted.or_identifier` in
# backticks, a two-hump type name, or a snake_case identifier.
_QUERY_TOKEN = re.compile(
    r"`([A-Za-z_][\w.]{2,})`|(\b[A-Z][a-z0-9]+[A-Z]\w*)|(\b[a-z0-9]+_[a-z0-9_]{2,})\b"
)
_STOP = {"the", "and", "for", "with", "this", "that", "not", "all", "are", "can", "use"}


def symbol_queries(request: str, limit: int = MAX_SYMBOL_QUERIES) -> list[str]:
    """Identifiers worth asking a symbol server about, in the order the request names them."""
    queries: list[str] = []
    for match in _QUERY_TOKEN.finditer(request):
        token = next(g for g in match.groups() if g)
        lowered = token.lower()
        if lowered in _STOP or any(part in _STOP for part in lowered.split(".")):
            continue
        if lowered not in queries:
            queries.append(lowered)
        if len(queries) >= limit:
            break
    return queries


def diagnostic_item(diag: Diagnostic) -> ContextItem:
    """One diagnostic, cited as `file:line:column severity: message`. An error on the file a
    step is about ranks with the failure it explains; warnings and notes keep the lsp priority."""
    line = diag.line or 1
    text = diag.location + (f" {diag.severity}: {diag.message}" if diag.message else "")
    code = f" ({diag.code})" if diag.code else ""
    return ContextItem.make(
        "lsp",
        text,
        f"{diag.tool or 'language server'} diagnostic{code}",
        path=diag.file,
        line_range=(line, line),
        priority=PRIORITY["failure"] if diag.severity == "error" else PRIORITY["lsp"],
        confidence=0.95,
    )


class LspProvider:
    """One runtime's language server: discovery, bounded caching, invalidation, shutdown."""

    def __init__(self, env: ExecutionEnvironment, *, enabled: bool = True) -> None:
        self.env = env
        self.enabled = enabled
        self.spec: LspServerSpec | None = None
        self.client: LspClient | None = None
        self._diagnostics: dict[str, tuple[str, list[ContextItem]]] = {}
        # workspace symbols, keyed by (edit generation, the queries): any edit replays them
        self._symbols: tuple[Any, list[ContextItem]] = (None, [])
        self._generation = 0
        self._failures = 0
        self._stopped: str | None = None  # attempts used up: why this runtime runs without

    # ---------------------------------------------------------------- lifecycle

    def bind(self, spec: LspServerSpec | None) -> None:
        """The adapter's answer for this repository. None means no server: every call below
        becomes a no-op, never an error (a repository without a language server is normal)."""
        if self._stopped is not None:
            return  # a runtime that already gave up stays given up, with its reason
        self.spec = spec if self.enabled and spec is not None else None

    def _wrap(self) -> list[str]:
        """Sandbox prefix for the server: the repository's boundary, no network."""
        sandbox = Sandbox()
        if not sandbox.enabled:
            return []
        profile = build_profile(self.env, network=False, read_only_repo=False)
        return [SANDBOX_EXEC, "-p", profile.text]

    async def _server(self) -> LspClient | None:
        if self.spec is None or self._stopped is not None:
            return None
        if self.client is None:
            client = LspClient(
                self.spec, self.env, request_timeout=REQUEST_TIMEOUT, wrap=self._wrap()
            )
            try:
                await client.start()
            except (LspError, OSError) as exc:
                await self._give_up(f"{self.spec.argv[0]} did not start: {exc}")
                return None
            self.client = client
        return self.client

    async def _give_up(self, reason: str, client: LspClient | None = None) -> None:
        """Drop the client and count the attempt; MAX_FAILURES makes the reason permanent."""
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        self._failures += 1
        if self._failures >= MAX_FAILURES:
            self._stopped = reason

    def invalidate(self, rel: str | None = None) -> None:
        """An edit: what we cached for that file described the file *as it was* (an entry is
        re-fetched when the file's hash says otherwise, so this is the fast path). Workspace
        symbols span files — any edit rebuilds them."""
        if rel is not None:
            self._diagnostics.pop(rel, None)
        else:
            self._diagnostics.clear()
        self._symbols = (None, [])
        self._generation += 1

    async def close(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()

    def note(self) -> str | None:
        """Why this runtime has no LSP context (None: healthy, disabled, or never attempted)."""
        return self._stopped

    # ---------------------------------------------------------------- results

    async def _diagnostics_for(self, rel: str, client: LspClient) -> list[ContextItem]:
        path = self.env.repo_root / rel
        if not path.is_file():
            return []
        fingerprint = file_hash(path) or ""
        cached = self._diagnostics.get(rel)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        diags = await client.diagnostics(rel, wait=DIAGNOSTIC_WAIT)
        items = [diagnostic_item(d) for d in diags if d.file == rel][:MAX_DIAGNOSTIC_ITEMS]
        self._diagnostics[rel] = (fingerprint, items)
        return list(items)

    async def _symbol_items(self, client: LspClient, request: str) -> list[ContextItem]:
        """Workspace symbols the request names, cited as `path:start-end name (kind)` across
        whatever files the server indexes. Rebuilt whenever anything was edited."""
        queries = symbol_queries(request)
        key = (self._generation, tuple(queries))
        if not queries or self._symbols[0] == key:
            return list(self._symbols[1])
        items: list[ContextItem] = []
        for query in queries:
            try:
                symbols = await client.workspace_symbols(query)
            except LspError:  # a server without the capability answers this way: not an error
                continue
            for symbol in symbols[:MAX_SYMBOL_RESULTS]:
                loc = symbol.location
                items.append(
                    ContextItem.make(
                        "lsp",
                        f"{loc} {symbol.name} ({symbol.kind})",
                        f"workspace symbol `{query}`",
                        path=loc.path,
                        line_range=(loc.line, loc.end_line),
                        priority=PRIORITY["lsp"],
                        confidence=0.8,
                    )
                )
        self._symbols = (key, items)
        return list(items)

    # ---------------------------------------------------------------- collectors

    def collector(self) -> Any:
        """The context engine's `extra` collector: diagnostics for this step's focus files,
        then symbols the request names. Never raises (the engine would record a dropped
        source either way; this way the attempt also counts toward the runtime's budget)."""

        async def collect(task: Any) -> list[ContextItem]:
            if self.spec is None or self._stopped is not None:
                return []
            client = await self._server()
            if client is None:
                return []
            try:
                focus = list(dict.fromkeys(task.focus_paths))[:MAX_FOCUS_FILES]
                items: list[ContextItem] = []
                for rel in focus:
                    items.extend(await self._diagnostics_for(rel, client))
                items.extend(await self._symbol_items(client, str(task.request)))
                return items
            except LspError as exc:
                await self._give_up(reason=f"language server request failed: {exc}", client=client)
                return []
            except OSError as exc:
                await self._give_up(reason=f"language server is unusable: {exc}", client=client)
                return []

        collect.__name__ = "lsp"
        return collect
