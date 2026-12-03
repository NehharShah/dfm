"""Everything one DFM invocation needs, wired once.

    config → execution environment → process manager → policy → session trace
           → models (Apple FM, MLX coders) → router → providers

Commands build a Runtime, do their work through it, and close it with an
honest status. Every model, policy and integration event lands in the session trace.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dfm.config import ConfigOverrides, DFMConfig, LoadedConfig, StateDirs, load_config, state_dirs
from dfm.config.model import LocalModelSettings
from dfm.execution import ExecutionEnvironment
from dfm.integrations.mcp import MCPRegistry
from dfm.integrations.reflex import ReflexProvider
from dfm.integrations.repocanon import RepoCanonProvider
from dfm.integrations.repokg import RepoKGProvider
from dfm.lsp.provider import LspProvider
from dfm.models.apple import AppleFMModel
from dfm.models.base import Model
from dfm.models.daemon import socket_path
from dfm.models.mlx.discovery import describe_dir
from dfm.models.mlx.model import LocalModelSpec, MLXModel
from dfm.models.openai_compat import OpenAICompatibleModel, lookup_catalog
from dfm.models.pool import ModelPool
from dfm.models.presets import performance_bounds
from dfm.models.resources import Admission, ModelResourceManager
from dfm.observability import configure_logging, summarize
from dfm.observability import start as start_metrics
from dfm.observability import write as write_metrics
from dfm.observability.metrics import MetricsSink
from dfm.orchestration.hooks import BLOCKING_STAGES, HookVerdict, run_hook
from dfm.policy import Approver, InteractiveApprover, Policy, ProposedAction
from dfm.processes import ProcessManager, ProcessRegistry, ProcessResult
from dfm.routing import RouteDecision, Router
from dfm.security.sandbox import Sandbox
from dfm.sessions import Session, SessionStatus, SessionStore, trace_policy
from dfm.tools.git.hardening import harden_process
from dfm.tools.shell.runner import CommandRunner

_log = logging.getLogger("dfm.session")
EventListener = Callable[[str, dict[str, Any]], None]


def _local_coders(
    config: DFMConfig,
    env: ExecutionEnvironment,
    resources: ModelResourceManager,
    primary: Model | None,
    small: Model | None,
    daemon_socket: Path | None = None,
) -> tuple[Model | None, Model | None]:
    """Configured coders (lazy: nothing loads until first use). Same weights → one instance.

    `mlx` reads weights off disk; `openai_compatible` points at a loopback endpoint already
    verified by configuration (ADR 0018). Clockwise the slots may mix providers."""
    context_cap, pacing = performance_bounds(config.models)

    def bounded(ctx: int) -> int:
        return min(ctx, context_cap) if context_cap else ctx

    def endpoint(role: str, slot: LocalModelSettings) -> OpenAICompatibleModel:
        entry, _matched = lookup_catalog(slot.model)
        return OpenAICompatibleModel(
            role,
            base_url=slot.base_url,
            model=slot.model,
            api_key=slot.api_key,
            timeout_s=float(slot.timeout_s),
            native_tools=entry.native_tools,
            thinking=entry.thinking,
            context=bounded(min(entry.context, slot.context)),
        )

    if primary is None and config.models.primary.model:
        if config.models.primary.provider == "openai_compatible":
            primary = endpoint("dfm-primary", config.models.primary)
        else:
            path = Path(config.models.primary.model).expanduser()
            primary = MLXModel(
                LocalModelSpec(
                    "primary",
                    path,
                    path.name,
                    bounded(config.models.primary.context),
                    thermal_limit=pacing,
                    seed=config.models.seed,
                ),
                env,
                resources=resources,
                daemon_mode=config.models.daemon,
                daemon_socket=daemon_socket,
            )
    if small is None and config.models.fallback.model:
        if config.models.fallback.provider == "openai_compatible":
            small = endpoint("dfm-small", config.models.fallback)
        else:
            path = Path(config.models.fallback.model).expanduser()
            same = isinstance(primary, MLXModel) and primary.spec.path.resolve() == path.resolve()
            if not same:
                small = MLXModel(
                    LocalModelSpec(
                        "small",
                        path,
                        path.name,
                        bounded(config.models.fallback.context),
                        thermal_limit=pacing,
                        seed=config.models.seed,
                    ),
                    env,
                    resources=resources,
                )
    return primary, small  # coder("primary") falls back to small when primary is None


@dataclass
class Runtime:
    repo: Path
    loaded: LoadedConfig
    dirs: StateDirs
    env: ExecutionEnvironment
    pm: ProcessManager
    policy: Policy
    store: SessionStore
    session: Session
    pool: ModelPool
    router: Router
    canon: RepoCanonProvider
    graph: RepoKGProvider
    reflex: ReflexProvider
    mcp: MCPRegistry
    lsp: LspProvider
    metrics: MetricsSink | None = None
    # how this runtime was made: a nested one (worktree) must be made the same way, or
    # `--offline` and the developer's approver would be lost inside it
    overrides: ConfigOverrides | None = None
    approver: Approver | None = None
    # live observers of `event` (the interactive session's display); never part of the trace
    listeners: list[EventListener] = field(default_factory=lambda: [])

    @classmethod
    def create(
        cls,
        repo: Path,
        *,
        request: str,
        mode: str,
        overrides: ConfigOverrides | None = None,
        approver: Approver | None = None,
        apple: Model | None = None,
        small: Model | None = None,
        primary: Model | None = None,
        fm_binary: str | None = None,
    ) -> Runtime:
        harden_process()  # DFM's own git processes ignore repository fsmonitor commands
        repo = repo.resolve()
        loaded = load_config(repo, overrides)
        config = loaded.config
        dirs = state_dirs()
        # Reflex reads <sessions>/*.jsonl; with export disabled traces stay in a subdirectory it never scans.
        export = config.integrations.reflex.session_export
        store = SessionStore(dirs.sessions if export else dirs.sessions / "private")
        session = store.create(repo, request, mode=mode)
        configure_logging(dirs.data / "logs")
        env = ExecutionEnvironment.create(
            repo, config, session_id=session.id, overrides=overrides, dirs=dirs
        )
        pm = ProcessManager(ProcessRegistry(dirs.processes), session_id=session.id)
        policy = Policy(config, approver or InteractiveApprover())  # no TTY → ASK becomes DENY
        trace_policy(policy, store, session)
        if config.hooks.pre_action:
            # the hook's own command is authorized with the hook suppressed: no nesting,
            # no recursion (issue #41 / ADR 0024)
            pre_runner = CommandRunner(
                env, pm, policy, proposed_by="developer-hook", wrap=Sandbox().wrap
            )

            async def pre_action_hook(action: ProposedAction) -> str | None:
                verdict = await run_hook(
                    list(config.hooks.pre_action),
                    stage="pre_action",
                    payload={
                        "action": {
                            "summary": action.summary,
                            "action_class": action.action_class.value,
                            "proposed_by": action.proposed_by,
                            "note": action.note or "",
                        }
                    },
                    runner=pre_runner,
                    fail_closed=True,
                    timeout=config.hooks.timeout_s,
                )
                return verdict.deny

            policy.pre_action_hook = pre_action_hook

        def on_recovery(failed: str, fallback: str, reason: str) -> None:
            store.append(session, "recovery", failed=failed, fallback=fallback, reason=reason)

        if apple is None and config.models.apple.enabled:
            binary = fm_binary or shutil.which("fm")
            if binary:
                apple = AppleFMModel(pm, env, binary=binary)
        resources = ModelResourceManager()
        primary, small = _local_coders(
            config, env, resources, primary, small, daemon_socket=socket_path(dirs.data)
        )
        pool = ModelPool(apple=apple, small=small, primary=primary, on_recovery=on_recovery)

        def on_decision(decision: RouteDecision) -> None:
            store.append(
                session,
                "route_decision",
                route=decision.route.value,
                coder=decision.coder,
                intent=decision.effective_intent.value,
                ambiguous=decision.ambiguous,
                source=decision.source,
                confidence=decision.confidence,
                reasons=list(decision.reasons),
            )

        router = Router(pool.helper(), on_decision=on_decision)
        primary_c = (
            describe_dir(Path(config.models.primary.model).expanduser())
            if config.models.primary.model
            else None
        )
        small_c = (
            describe_dir(Path(config.models.fallback.model).expanduser())
            if config.models.fallback.model
            else None
        )
        if primary_c is not None:
            loaded_primary = primary if isinstance(primary, MLXModel) else None
            router.add_adjuster(
                resources.router_adjuster(
                    primary_c,
                    small_c,
                    config.models.primary.context,
                    primary_loaded=lambda: loaded_primary is not None and loaded_primary.loaded,
                )
            )
        integrations = config.integrations
        canon = RepoCanonProvider(enabled=integrations.repocanon.enabled, cache_root=dirs.cache)
        graph = RepoKGProvider(
            enabled=integrations.repokg.enabled,
            cache_root=dirs.cache,
            github=config.network.github == "allow",
        )

        def trace(event_type: str, **payload: Any) -> None:
            store.append(session, event_type, **payload)

        runner = CommandRunner(env, pm, policy, proposed_by="dfm", on_event=trace)

        async def run_reflex(argv: Sequence[str], cwd: Path) -> ProcessResult | None:
            outcome = await runner.run(argv, cwd=cwd, timeout=60)
            return outcome.result

        reflex = ReflexProvider(
            run_reflex,
            enabled=integrations.reflex.enabled and integrations.reflex.use_handbook,
            use_skills=integrations.reflex.use_skills,
        )
        lsp = LspProvider(env, enabled=integrations.lsp.enabled)
        mcp = MCPRegistry(env, config.mcp)
        rt = cls(
            repo,
            loaded,
            dirs,
            env,
            pm,
            policy,
            store,
            session,
            pool,
            router,
            canon,
            graph,
            reflex,
            mcp,
            lsp,
            start_metrics(session.id),
            overrides,
            approver,
        )
        for coder in (primary, small):
            if isinstance(coder, MLXModel):
                coder.on_admission = rt.admitted
        return rt

    def admitted(self, model: str, admission: Admission) -> None:
        """A local model is loading with a reduced context: say so (closing apps would give the
        full one). A refusal is the model's error, which the pool records as a recovery."""
        if admission.decision != "reduce_context":
            return
        self.event(
            "note",
            text=f"{model}: {admission.reason}",
            model=model,
            admission=admission.decision,
            context=admission.context,
        )

    def event(self, event_type: str, **payload: Any) -> None:
        self.store.append(self.session, event_type, **payload)
        _log.info(event_type, extra={"session": self.session.id, "payload": payload})
        for listener in self.listeners:
            try:
                listener(event_type, payload)
            except Exception:  # a display bug must never stop the work it displays
                _log.exception("event listener failed on %s", event_type)

    async def notify(self, event: str, detail: str = "") -> None:
        """Run the configured `[notify] command` with the event name appended: a fixed argv
        the developer wrote (authority: their own configuration), bounded, no shell, never
        able to alter what comes next (ADR 0020)."""
        argv = [*self.loaded.config.notify.command, event]
        if not argv[0]:
            return
        try:
            result = await self.pm.run(argv, self.env, timeout=15)
        except Exception as exc:
            _log.warning("notify hook failed: %s", exc)
            return
        if result.exit_code != 0:
            _log.warning(
                "notify hook %s exited %s: %s",
                event,
                result.exit_code,
                (result.stderr or result.stdout)[:200],
            )
        if detail:
            _log.info("notify hook %s detail: %s", event, detail[:200])

    def set_security_modes(self, *, mode: str | None = None, approval: str | None = None) -> None:
        """Cycle/set the sandbox mode or approval policy; the change is recorded in the
        trace (`security_mode`) — every mode switch a person made is evidence, not state
        that drifts silently (issue #43)."""
        policy = self.policy
        if mode is not None:
            policy.sandbox_mode = mode
        if approval is not None:
            policy.approval_policy = approval
        self.event("security_mode", mode=policy.sandbox_mode, approval=policy.approval_policy)

    async def hook(self, stage: str, payload: dict[str, Any]) -> HookVerdict:
        """Run a configured lifecycle hook (issue #41): empty config is a silent no-op;
        every stage that is not `pre_action` fails open (its verdict is notes/checks, never
        a silent adoption of the hook's words as ours)."""
        argv = list(getattr(self.loaded.config.hooks, stage, []))
        if not argv:
            return HookVerdict()
        runner = CommandRunner(
            self.env, self.pm, self.policy, proposed_by="developer-hook", wrap=Sandbox().wrap
        )
        verdict = await run_hook(
            argv,
            stage=stage,
            payload=payload,
            runner=runner,
            fail_closed=stage in BLOCKING_STAGES,
            timeout=self.loaded.config.hooks.timeout_s,
        )
        if verdict.note:
            self.event("note", text=f"hook[{stage}]: {verdict.note}")
        # "add a check": run it right here, through the same runner (classify, policy,
        # sandbox, stdin), and let a failing check deny a blocking stage
        for check in verdict.checks:
            outcome = await runner.run(check, timeout=self.loaded.config.hooks.timeout_s)
            result = outcome.result
            ok = result is not None and not result.timed_out and result.exit_code == 0
            self.event(
                "note",
                text=f"hook[{stage}] check {'ok' if ok else 'FAILED'}: {' '.join(check)}",
            )
            if not ok and stage in BLOCKING_STAGES:
                verdict.deny = verdict.deny or f"hook check failed: {' '.join(check)}"
        return verdict

    async def close(self, status: SessionStatus, summary: str = "") -> None:
        if self.loaded.config.hooks.session_end:
            with contextlib.suppress(Exception):  # an observer never breaks our own close
                await self.hook(
                    "session_end",
                    {"status": str(status), "summary": summary[:400]},
                )
        await self.mcp.close()  # extension servers are ours for the session: stop them first
        await self.lsp.close()  # the language server outlives nothing: stop it either
        for model in (self.pool.primary, self.pool.small):
            if isinstance(model, MLXModel):
                await model.unload()
        await self.pm.stop_all()
        self.store.complete(self.session, status, summary)
        self.write_metrics()
        self.env.close()

    def write_metrics(self) -> Path | None:
        """`<data>/metrics/<session>.json`: never fails a command."""
        try:
            record = self.store.load(self.session.id)
            wall_ms = (time.monotonic() - self.metrics.started) * 1000 if self.metrics else 0.0
            summary = summarize(record.header, record.events, self.metrics, wall_ms)
            summary["status"] = record.status
            return write_metrics(self.dirs.data / "metrics", summary, self.metrics)
        except (OSError, ValueError) as exc:
            _log.warning("metrics not written: %s", exc)
            return None
