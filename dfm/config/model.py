"""Typed DFM configuration. Every default is documented in docs/config.md."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Rule = Literal["allow", "ask", "deny"]


class _Section(BaseModel):
    # TOML has native types, so strict mode costs nothing and stops "yes" becoming True.
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class RepoCanonSettings(_Section):
    enabled: bool = True


class RepoKGSettings(_Section):
    enabled: bool = True


class ReflexSettings(_Section):
    enabled: bool = True
    session_export: bool = True
    use_skills: bool = True
    use_handbook: bool = True


class LspSettings(_Section):
    # Diagnostics and symbols from the repository's language server, when it is installed.
    # No server (or one that fails) changes nothing but the context source list.
    enabled: bool = True


class IntegrationsSettings(_Section):
    repocanon: RepoCanonSettings = Field(default_factory=RepoCanonSettings)
    repokg: RepoKGSettings = Field(default_factory=RepoKGSettings)
    reflex: ReflexSettings = Field(default_factory=ReflexSettings)
    lsp: LspSettings = Field(default_factory=LspSettings)


class AppleModelSettings(_Section):
    enabled: bool = True
    remote: bool = False

    @field_validator("remote")
    @classmethod
    def _on_device_only(cls, value: bool) -> bool:
        if value:
            raise ValueError("Apple FM runs on-device only; Private Cloud Compute is never used")
        return value


class LocalModelSettings(_Section):
    # Only local providers exist: "mlx" reads weights from disk, "openai_compatible" talks to
    # a loopback endpoint (validated below). A hosted provider name is a validation error,
    # not a fallback.
    provider: Literal["mlx", "openai_compatible"] = "mlx"
    model: str = ""
    # openai_compatible only: http(s)://<loopback or resolving-to-loopback host>[:port]/v1 ...
    # checked at load and again at every connection and redirect (ADR 0018). Empty: unset.
    base_url: str = ""
    api_key: str = ""  # only if the local server insists on one; never a hosted credential path
    timeout_s: int = Field(default=60, ge=5, le=600)
    # target context; the resource manager may lower it. Below 1024 no agent step fits.
    context: int = Field(default=32768, ge=1024)


class MCPServer(_Section):
    """One opt-in stdio server. There is no URL field: remote servers are not representable
    here (issue #27 — they would be an explicit network decision of their own)."""

    command: list[str] = []
    enabled: bool = True
    timeout_s: int = Field(default=30, ge=1, le=600)


class NotifySettings(_Section):
    """`[notify] command`: a fixed local argv run on important headless events. The event name
    comes as the last argument (`approval` / `done`); DFM's own fixed call, no shell, bounded
    timeout — configured by you, outside the model's hands (ADR 0020)."""

    command: list[str] = []


class MCPSettings(_Section):
    """Model Context Protocol servers: off until the developer opts in, stdio only."""

    enabled: bool = False
    servers: dict[str, MCPServer] = {}


class ModelsSettings(_Section):
    apple: AppleModelSettings = Field(default_factory=AppleModelSettings)
    primary: LocalModelSettings = Field(default_factory=LocalModelSettings)
    fallback: LocalModelSettings = Field(default_factory=LocalModelSettings)
    # macOS thermal pressure at which local generation slows down to let the laptop cool
    thermal_limit: Literal["off", "moderate", "heavy"] = "moderate"
    # fixed sampling seed for reproducible runs (benchmarks); unset: a fresh one each process
    seed: int | None = Field(default=None, ge=0)
    # how hard a reasoning model thinks per agent step: auto is medium, high right after a
    # failed edit or error (the template default can be the most expensive level)
    reasoning: Literal["auto", "low", "medium", "high"] = "auto"
    # what the machine is for right now: quiet caps context and paces from moderate pressure,
    # balanced uses the configured values, maximum never pauses for heat (docs/guide.md)
    performance: Literal["quiet", "balanced", "maximum"] = "balanced"
    # a resident model shared over a local Unix socket by this machine's sessions: off keeps
    # one worker-per-session, attach uses a running daemon only, managed also starts one
    daemon: Literal["off", "attach", "managed"] = "off"

    @field_validator("primary", "fallback")
    @classmethod
    def _loopback_endpoint(cls, value: "LocalModelSettings") -> "LocalModelSettings":
        """A wrong base_url is a config error about this endpoint, reported without a fallback."""
        if value.base_url:
            from dfm.models.openai_compat import validate_loopback_url

            validate_loopback_url(value.base_url)
        return value


class HooksSettings(_Section):
    """Developer-only lifecycle hooks (issue #41): fixed local argv, redacted JSON on stdin.

    Hooks can only **deny** or add a note/check — they can never allow anything policy
    denied or loosen a limit (authority order: security policy outranks them). A timeout,
    crash or malformed answer fails closed for `pre_action`. A repository's config cannot
    define any of this: the repo allowlist refuses every key here (ADR 0024)."""

    pre_action: list[str] = []
    post_action: list[str] = []
    pre_done: list[str] = []
    session_start: list[str] = []
    session_end: list[str] = []
    timeout_s: float = Field(default=15.0, gt=0)


class NetworkSettings(_Section):
    remote_inference: Rule = "deny"
    github: Rule = "ask"
    git_remote: Rule = "ask"
    package_registries: Rule = "ask"
    documentation: Rule = "ask"
    container_registries: Rule = "ask"
    blockchain_rpc_read: Rule = "ask"
    blockchain_rpc_write: Rule = "deny"
    kubernetes: Rule = "ask"  # cluster reads; writes always ask with a hard confirmation
    other_network: Rule = "deny"


class CommandRule(_Section):
    """One durable, reviewable prefix decision (issue #43): `allow`, `prompt` or
    `forbid`. The classifier still rules first — an `allow` here never lifts a destructive,
    privileged or UNKNOWN classification (T16), so the file records *preferences* for
    commands already classified, not permissions of its own."""

    prefix: str = ""
    decision: Literal["allow", "prompt", "forbid"] = "prompt"


class SecuritySettings(_Section):
    # Redaction, the protected-path denylist and the Git guard are not settings: they are
    # always on (AGENTS.md runtime safety rules). Only what has an off position is here.
    repo_filesystem_boundary: bool = True
    # Writes to kube contexts/namespaces that look like production (prod, production, live)
    allow_production_cluster_writes: bool = False
    # what the sandbox allows, separately from when a human is asked (issue #43):
    # read-only refuses everything but reads, workspace-write is today's behavior, full
    # asks each non-read action with the typed hard confirmation
    sandbox_mode: Literal["read-only", "workspace-write", "full"] = "workspace-write"
    # when a human gets asked at all: ask = today's matrix; auto = classified-safe actions
    # never interrupt (the classifier, deterministic, is the reviewer); never = ASK denies
    approval_policy: Literal["ask", "auto", "never"] = "ask"
    # developer-config only (user layer); a repository cannot add rules (allowlist eclipse)
    command_rules: list[CommandRule] = []


class GitSettings(_Section):
    prefer_worktree_for_large_tasks: bool = True


class LimitsSettings(_Section):
    # files above this are not read into model context (a stub instead)
    read_text_bytes: int = Field(default=256 * 1024, ge=1024, le=64 * 1024 * 1024)
    read_range_lines: int = Field(default=2000, ge=10, le=100_000)
    # output tokens one task may generate in all, across steps and retries (bounds its energy)
    task_output_tokens: int = Field(default=50_000, ge=1000, le=10_000_000)
    # minutes one task may run before DFM stops it and reports (checked between steps)
    task_minutes: int = Field(default=15, ge=1, le=24 * 60)


class VerificationSettings(_Section):
    """What runs between edits while a task is in progress (the final verification always runs
    the full suite, type check and lint before anything is reported as done)."""

    # "targeted": rerun the failing test, else a type check, instead of the whole suite after
    # every edit. "full": the suite after every edit (the original strategy; compare in benches).
    inner_scope: Literal["targeted", "full"] = "targeted"
    # seconds a targeted inner check may run before it is stopped (a whole suite gets 600)
    inner_time_s: int = Field(default=120, ge=5, le=3600)
    # whole-suite runs after edits one task may trigger (baseline and final verification are
    # outside this budget and always run)
    full_run_budget: int = Field(default=8, ge=1, le=100)


class DFMConfig(_Section):
    integrations: IntegrationsSettings = Field(default_factory=IntegrationsSettings)
    models: ModelsSettings = Field(default_factory=ModelsSettings)
    network: NetworkSettings = Field(default_factory=NetworkSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    git: GitSettings = Field(default_factory=GitSettings)
    limits: LimitsSettings = Field(default_factory=LimitsSettings)
    verification: VerificationSettings = Field(default_factory=VerificationSettings)
    mcp: MCPSettings = Field(default_factory=MCPSettings)
    notify: NotifySettings = Field(default_factory=NotifySettings)
    hooks: HooksSettings = Field(default_factory=HooksSettings)
