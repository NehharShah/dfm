"""Language-server context (#22): diagnostics and symbols reach the model's context as
provenance-tagged `lsp` items, go stale when their file is edited, and change nothing at all
when there is no server — the acceptance criteria for wiring `dfm/lsp` into context."""

import sys
from pathlib import Path

import pytest

from dfm.config import ConfigOverrides, DFMConfig, state_dirs
from dfm.context.engine import ContextEngine, Task, TokenBudget
from dfm.execution import ExecutionEnvironment
from dfm.lsp.provider import LspProvider, symbol_queries
from dfm.orchestration.agent import AgentLoop
from dfm.orchestration.runtime import Runtime
from dfm.provenance import PRIORITY
from dfm.tools.languages import LspServerSpec, PythonAdapter
from tests import repo_fixtures as fx
from tests.helpers import DONE, FIX, ScriptedCoder
from tests.test_lsp import fake_spec

MISSING = LspServerSpec("Ghost", ("no-such-language-server-abc",), "python", (".py",))


@pytest.fixture
def env(tmp_path: Path) -> ExecutionEnvironment:
    repo = fx.write(
        tmp_path / "r",
        {
            "calc.py": "def add(a, b):\n    return a - b\n",
            "helper.py": "TOTAL = 3\n",
        },
    )
    environ = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
    }
    return ExecutionEnvironment.create(
        repo, DFMConfig(), session_id="lsp-ctx", environ=environ, dirs=state_dirs(environ)
    )


async def build(
    env: ExecutionEnvironment,
    provider: LspProvider,
    request: str = "what broke?",
    focus: list[str] | None = None,
) -> list:
    engine = ContextEngine(env, None, extra=[provider.collector()])
    bundle = await engine.build(Task(request, focus_paths=focus or ["calc.py"]), TokenBudget(4000))
    return [i for i in bundle.items if i.source == "lsp"]


async def test_a_compiled_error_arrives_with_exact_file_and_line(
    env: ExecutionEnvironment, tmp_path: Path
) -> None:
    """Acceptance 1: a file the step risks edits with a typecheck failure carries the exact
    file, line, column and message as a context item at priority `failure` (errors outrank
    the plain lsp priority so the loop sees them where it looks for what is wrong)."""
    provider = LspProvider(env)
    provider.bind(fake_spec(tmp_path))
    try:
        items = await build(env, provider, focus=["calc.py"])
        assert items, "no diagnostics reached the context"
        assert any(
            i.content.startswith("calc.py:2:5") and "bad return" in i.content for i in items
        ), [i.content for i in items]
        error = next(i for i in items if "bad return" in i.content)
        assert error.priority == PRIORITY["failure"]
        assert error.path == "calc.py" and error.line_range == (2, 2)
        assert "diagnostic" in error.reason and "tool-output" not in error.reason
    finally:
        await provider.close()


async def test_symbols_span_modules_with_path_and_range_citations(
    env: ExecutionEnvironment, tmp_path: Path
) -> None:
    """Acceptance 2: symbols the request names come back citing both modules, each with its
    path and line range."""
    provider = LspProvider(env)
    provider.bind(fake_spec(tmp_path))
    try:
        items = await build(env, provider, request="show me `calc_helper` please")
        cited = {i.path for i in items if "workspace symbol" in i.reason}
        assert cited == {"calc.py", "helper.py"}, [i.content for i in items]
        for item in items:
            if item.path == "helper.py":
                assert item.content.startswith("helper.py:") and "_second" in item.content
                assert item.line_range == (1, 1)
    finally:
        await provider.close()


async def test_an_edit_drops_the_cached_answer_and_a_quiet_reread_hits_the_cache(
    env: ExecutionEnvironment, tmp_path: Path
) -> None:
    """Acceptance 3: editing the file invalidates what the server said about it — the very
    next collection carries diagnostics from the *new* content — and with no edit and no edit
    generation bump, the cached answer stands (no second fetch)."""
    provider = LspProvider(env)
    provider.bind(fake_spec(tmp_path))
    try:
        first = await build(env, provider, focus=["calc.py"])
        assert any("bad return" in i.content for i in first)

        # the cache holds: a reread without changes fetches nothing new (the server's own
        # version counter would say so if it did)
        again = await build(env, provider, focus=["calc.py"])
        assert [i.content for i in again] == [i.content for i in first]

        path = env.repo_root / "calc.py"
        path.write_text(path.read_text() + "# the developer changed this\n")
        provider.invalidate("calc.py")
        second = await build(env, provider, focus=["calc.py"])
        assert any("after edit v2" in i.content for i in second), [i.content for i in second]
        assert not any("bad return" in i.content for i in second)

        # and the hash check alone (no hook) would also refuse the stale entry
        path.write_text(path.read_text() + "# again\n")
        third = await build(env, provider, focus=["calc.py"])
        assert any("after edit v3" in i.content for i in third)
    finally:
        await provider.close()


async def test_without_a_server_the_context_is_exactly_as_before(
    env: ExecutionEnvironment, tmp_path: Path
) -> None:
    """Acceptance 4: no server (or one that will not start) changes nothing about the context
    build, and says why."""
    plain = ContextEngine(env, None)
    baseline = await plain.build(Task("what broke?", focus_paths=["calc.py"]), TokenBudget(4000))

    disabled = LspProvider(env, enabled=False)
    disabled.bind(fake_spec(tmp_path))  # config off: the adapter's answer is ignored
    deleted = ContextEngine(env, None, extra=[disabled.collector()])
    skipped = await deleted.build(Task("what broke?", focus_paths=["calc.py"]), TokenBudget(4000))
    assert [(i.source, i.content_hash) for i in skipped.items] == [
        (i.source, i.content_hash) for i in baseline.items
    ]
    assert disabled.note() is None  # never attempted, not a failure

    ghost = LspProvider(env)
    ghost.bind(MISSING)
    engine = ContextEngine(env, None, extra=[ghost.collector()])
    with_ghost = await engine.build(
        Task("what broke?", focus_paths=["calc.py"]), TokenBudget(4000)
    )  # first attempt fails to start — still builds, still identical
    assert [(i.source, i.content_hash) for i in with_ghost.items] == [
        (i.source, i.content_hash) for i in baseline.items
    ]
    assert await ghost.collector()(Task("x", focus_paths=["calc.py"])) == []  # second attempt
    note = ghost.note()
    assert note is not None and "did not start" in note
    await ghost.close()


def test_symbol_queries_take_named_identifiers_in_order() -> None:
    assert symbol_queries("In `mod.fn` and CalcHelper and some_goal helper") == [
        "mod.fn",
        "calchelper",
        "some_goal",
    ]
    assert not symbol_queries("the and for")  # plain prose names nothing


async def test_the_loop_selects_lsp_items_into_the_next_step(
    calc_repo: Path,
    git,  # type: ignore[no-untyped-def]
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 1 at loop level: after the baseline failure, the model's next prompt context
    carries an `lsp` item for the failing file, and an edit makes the adapter-provided server
    republish for the changed file (invalidate on patch)."""
    monkeypatch.setattr(PythonAdapter, "lsp_server", lambda self: fake_spec(tmp_path))
    coder = ScriptedCoder(FIX, DONE)
    overrides = ConfigOverrides(offline=True, settings={"integrations.lsp.enabled": True})
    rt = Runtime.create(
        calc_repo, request="fix the failing test", mode="implement", overrides=overrides
    )
    try:
        loop = AgentLoop(rt, coder=coder)
        outcome = await loop.run("fix the failing test")
        assert outcome.status == "completed", outcome.report()
        events = rt.store.load(rt.session.id).events
        buckets = [
            e
            for e in events
            if e.get("type") == "context_selected"
            and any(i.get("source") == "lsp" for i in e.get("items", []))
        ]
        assert buckets, [e["type"] for e in events]
        cited = [
            i.get("path") for e in buckets for i in e.get("items", []) if i.get("source") == "lsp"
        ]
        assert cited, "lsp items had no path"
        # the sequence above also edited src/calc/ops.py, which the provider invalidates:
        # whatever the server answered about it later answered from the edited content
        # (asserted exactly, file by file, in the engine-level invalidation test)
        await rt.close(outcome.session_status, outcome.summary)
    finally:
        await rt.lsp.close()
