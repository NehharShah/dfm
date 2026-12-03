"""Decide allow / ask / deny for a proposed action, independent of who proposed it.

`evaluate` is pure given config and the session's approvals. `authorize` adds the
human: it asks through an Approver when the verdict is ASK. Without an interactive
user, ASK means DENY.
"""

import asyncio
import contextlib
import re
import sys
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Protocol

from rich.console import Console
from rich.markup import escape as rich_escape

from dfm.config.model import DFMConfig
from dfm.policy.types import (
    KEY_MATERIAL,
    ActionClass,
    Confirmation,
    Decision,
    NetworkCategory,
    PolicyVerdict,
    ProposedAction,
)

_DEFAULTS: dict[ActionClass, tuple[Decision, Confirmation]] = {
    ActionClass.SAFE_READ: (Decision.ALLOW, Confirmation.NONE),
    ActionClass.SAFE_LOCAL: (Decision.ALLOW, Confirmation.NONE),
    ActionClass.SAFE_BUILD: (Decision.ALLOW, Confirmation.NONE),
    ActionClass.WORKTREE_WRITE: (Decision.ALLOW, Confirmation.NONE),
    # Network-bound classes: the network rule decides; without a category, ask.
    ActionClass.PACKAGE_NETWORK: (Decision.ALLOW, Confirmation.NONE),
    ActionClass.REMOTE_READ: (Decision.ALLOW, Confirmation.NONE),
    ActionClass.LOCAL_STATE_CHANGE: (Decision.ASK, Confirmation.NORMAL),
    ActionClass.REMOTE_WRITE: (Decision.ASK, Confirmation.NORMAL),
    ActionClass.LOCAL_DESTRUCTIVE: (Decision.ASK, Confirmation.NORMAL),
    ActionClass.UNKNOWN: (Decision.ASK, Confirmation.NORMAL),
    ActionClass.DESTRUCTIVE: (Decision.ASK, Confirmation.HARD),
    ActionClass.DESTRUCTIVE_REMOTE_WRITE: (Decision.ASK, Confirmation.HARD),
    ActionClass.PRIVILEGED: (Decision.ASK, Confirmation.HARD),
}

_NETWORK_BOUND = {ActionClass.PACKAGE_NETWORK, ActionClass.REMOTE_READ}
_CHAIN_WRITES = {ActionClass.REMOTE_WRITE, ActionClass.DESTRUCTIVE_REMOTE_WRITE}
_CLUSTER_WRITES = {
    ActionClass.REMOTE_WRITE,
    ActionClass.DESTRUCTIVE_REMOTE_WRITE,
    ActionClass.PRIVILEGED,
}
# "prod", "production", "live", "prd" as a word in a context/namespace name
PRODUCTION = re.compile(r"(^|[^a-z0-9])(prod|production|prd|live)([^a-z0-9]|$)", re.I)
_RANK = {Decision.ALLOW: 0, Decision.ASK: 1, Decision.DENY: 2}


class Approval(StrEnum):
    ONCE = "once"
    SESSION = "session"  # only honoured for NORMAL confirmations
    DENY = "deny"  # a person was asked and said no
    UNAVAILABLE = "unavailable"  # no one could be asked (no terminal); fails closed like DENY


class Approver(Protocol):
    async def ask(self, action: ProposedAction, verdict: PolicyVerdict) -> Approval: ...


class NonInteractiveApprover:
    """No human present: every ASK becomes DENY, with the ways forward in the reason."""

    async def ask(self, action: ProposedAction, verdict: PolicyVerdict) -> Approval:
        return Approval.UNAVAILABLE


class HookApprover(NonInteractiveApprover):
    """No terminal (ask still fails closed), but the developer's configured `[notify]` command
    hears "someone needs an approval" first. Hook failures are swallowed: the denial and the
    message that explains it are the point (ADR 0020)."""

    def __init__(self, on_ask: Callable[[ProposedAction], Awaitable[None]] | None = None) -> None:
        self._on_ask = on_ask

    async def ask(self, action: ProposedAction, verdict: PolicyVerdict) -> Approval:
        if self._on_ask is not None:
            with contextlib.suppress(Exception):  # a broken notify must not change policy
                await self._on_ask(action)
        return await super().ask(action, verdict)


class InteractiveApprover:
    def __init__(
        self,
        input_fn: Callable[[str], str] = input,
        console: Console | None = None,
        is_tty: Callable[[], bool] = lambda: sys.stdin.isatty(),
        ainput: Callable[[str], Awaitable[str]] | None = None,
    ) -> None:
        self._input = input_fn
        self._console = console or Console(stderr=True)
        self._is_tty = is_tty
        # the interactive session reads answers with its own (cancellable) prompt
        self._ainput = ainput

    async def _read(self, prompt: str) -> str:
        if self._ainput is not None:
            return await self._ainput(prompt)
        return await asyncio.to_thread(self._input, prompt)

    async def ask(self, action: ProposedAction, verdict: PolicyVerdict) -> Approval:
        if not self._is_tty():
            return Approval.UNAVAILABLE
        # Everything below except the class name comes from the model or the repository: shown
        # literally, so it cannot hide or restyle part of itself in the confirmation.
        self._console.print(
            f"[bold]{action.action_class}[/bold] proposed by {_shown(action.proposed_by)}: "
            f"{_shown(action.summary)}\n  reason: {_shown(verdict.reason)}"
        )
        if action.note:
            self._console.print(f"  note: {_shown(action.note)}")
        if action.command is not None:
            # the parts that were allowed without asking run in the same shell, with the same
            # network decision: the developer approves the line, not one word of it
            self._console.print(f"  as part of: {_shown(action.command)}")
        if verdict.confirmation is Confirmation.HARD:
            phrase = _plain(hard_phrase(action))
            typed = await self._read(f"Type '{phrase}' to allow once: ")
            return Approval.ONCE if typed.strip() == phrase else Approval.DENY
        answer = await self._read("Allow? [y] once / [s] this session / [N] no: ")
        match answer.strip().lower():
            case "y" | "yes":
                return Approval.ONCE
            case "s" | "session":
                return Approval.SESSION
            case _:
                return Approval.DENY


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # terminal escapes, keeping \t and \n


def _plain(text: str) -> str:
    return _CONTROL.sub("?", text)


def _shown(text: str) -> str:
    return rich_escape(_plain(text))


def hard_phrase(action: ProposedAction) -> str:
    return action.target or action.action_class.value


def _alternatives(action: ProposedAction, verdict: PolicyVerdict) -> str:
    """What the developer can do when nothing could ask them. Never suggests a way around a
    hard confirmation: those are typed by a person, in a session, every time."""
    run = "run it yourself, or start an interactive session (`dfm`) and approve it there"
    if verdict.confirmation is Confirmation.HARD:
        return f"{run}; it is never allowed without typing the target"
    if action.network is not None:
        return (
            f"{run}; to allow this kind of access for every run, set "
            f'network.{action.network.value} = "allow" in ~/.config/dfm/config.toml'
        )
    return f"{run}. Do not retry it or look for another way to the same effect"


VerdictListener = Callable[[ProposedAction, PolicyVerdict], None]


# issue #43: a command rule may never carry these to ALLOW (T16 stays true: UNKNOWN
# especially — there is no procedure the rules file knows for it)
RULE_CANNOT_ALLOW = frozenset(
    {
        ActionClass.LOCAL_DESTRUCTIVE,
        ActionClass.DESTRUCTIVE,
        ActionClass.DESTRUCTIVE_REMOTE_WRITE,
        ActionClass.PRIVILEGED,
        ActionClass.UNKNOWN,
    }
)
# approval auto's eligibility set: only classifications the reviewer made as safe
_AUTO_SAFE = frozenset({ActionClass.SAFE_READ, ActionClass.SAFE_BUILD, ActionClass.SAFE_LOCAL})


class Policy:
    def __init__(self, config: DFMConfig, approver: Approver | None = None) -> None:
        self._config = config
        self._approver: Approver = approver or NonInteractiveApprover()
        self._session_approvals: set[str] = set()
        self._listeners: list[VerdictListener] = []
        # deny-only developer hook on an allowed action (issue #41): wired by the runtime,
        # consulted after evaluate/ask, and never recursed (a hook's own command is
        # authorized with the hook suppressed, and a hook can only ever flip ALLOW down)
        self.pre_action_hook: Callable[[ProposedAction], Awaitable[str | None]] | None = None
        self._hook_depth = 0
        # issue #43: live, cycleable modes (config seeds them; the REPL's /mode changes them
        # and the change is traced)
        self.sandbox_mode: str = config.security.sandbox_mode
        self.approval_policy: str = config.security.approval_policy

    @property
    def config(self) -> DFMConfig:
        return self._config

    def subscribe(self, listener: VerdictListener) -> None:
        """Called with every final verdict (the session trace subscribes here)."""
        self._listeners.append(listener)

    def evaluate(self, action: ProposedAction) -> PolicyVerdict:
        if not action.inside_boundary:
            return PolicyVerdict(
                Decision.DENY,
                action.action_class,
                "outside the repository boundary",
                network=action.network,
                approved_by="policy",
            )

        # issue #43: sandbox mode first (what the sandbox permits), then rules of record
        if self.sandbox_mode == "read-only" and (action.action_class is not ActionClass.SAFE_READ):
            return PolicyVerdict(
                Decision.DENY,
                action.action_class,
                "sandbox mode: read-only allows reads only",
                network=action.network,
                approved_by="policy",
            )
        forbidden = self._command_rule(action)
        if forbidden is not None and forbidden.decision == "forbid":
            return PolicyVerdict(
                Decision.DENY,
                action.action_class,
                f"command rule: forbid {forbidden.prefix!r}",
                network=action.network,
                approved_by="policy",
            )

        decision, confirmation = _DEFAULTS[action.action_class]
        reason = f"{action.action_class} default"
        if (
            forbidden is not None
            and forbidden.decision == "allow"
            and action.action_class not in RULE_CANNOT_ALLOW
            and decision is Decision.ASK
        ):
            decision = Decision.ALLOW
            confirmation = Confirmation.NONE
            reason = f"command rule: allow {forbidden.prefix!r}"
        if action.network is not None:
            rule = Decision(getattr(self._config.network, action.network.value))
            if _RANK[rule] > _RANK[decision]:
                decision = rule
                confirmation = Confirmation.NORMAL if rule is Decision.ASK else confirmation
                reason = f"network.{action.network.value} = {rule}"
        elif action.action_class in _NETWORK_BOUND:
            decision, confirmation = Decision.ASK, Confirmation.NORMAL
            reason = f"{action.action_class} without a known network category"

        if (
            action.action_class is ActionClass.PRIVILEGED
            and KEY_MATERIAL in action.reasons
            and action.proposed_by.startswith("model")
        ):
            decision, confirmation = Decision.DENY, Confirmation.NONE
            reason = "key material on the command line, proposed by a model"
        elif (
            action.network is NetworkCategory.BLOCKCHAIN_RPC_WRITE
            and action.action_class in _CHAIN_WRITES
        ):
            decision, confirmation, reason = self._chain_write(action, decision, reason)
        if action.network is NetworkCategory.KUBERNETES and action.action_class in _CLUSTER_WRITES:
            decision, confirmation, reason = self._cluster_write(action, decision, reason)

        if (
            action.proposed_by.startswith("untrusted")
            and decision is Decision.ALLOW
            and action.action_class not in {ActionClass.SAFE_READ, ActionClass.SAFE_LOCAL}
        ):
            # derived from repository or tool output (a package name a test printed): a human
            # decides, whatever the network rules would allow on their own
            decision, confirmation = Decision.ASK, Confirmation.NORMAL
            reason = f"{reason}; proposed from untrusted output"
        # issue #43 precedence (ADR 0025): approval policy sets the general posture, a
        # specific command rule speaks over it for raises, `never` converts every ask that
        # survived those two, and the sandbox mode closes the sequence (full demands the
        # typed phrase for anything non-read that was not already denied)
        approval = self.approval_policy
        if (
            decision is Decision.ASK
            and approval == "auto"
            and action.action_class in _AUTO_SAFE
            and not action.proposed_by.startswith("untrusted")
        ):
            # deterministic: the classifier's SAFE_* write-up is the reviewer here —
            # no model is consulted, only its classification
            decision = Decision.ALLOW
            confirmation = Confirmation.NONE
            reason = f"approval policy: auto (classifier said {action.action_class.value})"
        rule = self._command_rule(action)
        if rule is not None and rule.decision == "prompt" and decision is Decision.ALLOW:
            decision = Decision.ASK
            confirmation = Confirmation.NORMAL
            reason = f"command rule: prompt {rule.prefix!r}"
        if decision is Decision.ASK and approval == "never":
            decision = Decision.DENY
            confirmation = Confirmation.NONE
            reason = "approval policy: never"
        if (
            self.sandbox_mode == "full"
            and decision is not Decision.DENY
            and action.action_class is not ActionClass.SAFE_READ
            and confirmation is not Confirmation.HARD
        ):
            decision = Decision.ASK
            confirmation = Confirmation.HARD
            reason = "sandbox mode: full (typed confirmation for every non-read action)"
        if decision is Decision.DENY:
            confirmation = Confirmation.NONE
        if (
            decision is Decision.ASK
            and confirmation is Confirmation.NORMAL
            and action.approval_key() in self._session_approvals
        ):
            return PolicyVerdict(
                Decision.ALLOW,
                action.action_class,
                "approved earlier in this session",
                network=action.network,
                approved_by="session",
            )
        return PolicyVerdict(
            decision,
            action.action_class,
            reason,
            confirmation=confirmation,
            network=action.network,
            approved_by="policy" if decision is not Decision.ASK else None,
        )

    def _command_rule(self, action: ProposedAction):  # type: ignore[no-untyped-def]
        """The developer's prefix rules for this command, longest match wins. Matched on
        the whole redacted command line (or, for non-shell actions, the summary)."""
        needle = action.command or action.summary
        best = None
        for rule in self._config.security.command_rules:
            if (
                rule.prefix
                and needle.startswith(rule.prefix)
                and (best is None or len(rule.prefix) > len(best.prefix))
            ):
                best = rule
        return best

    def _cluster_write(
        self, action: ProposedAction, decision: Decision, reason: str
    ) -> tuple[Decision, Confirmation, str]:
        """No silent cluster mutation: always a hard confirmation naming the context;
        an unknown or production-looking context is denied unless the user's config allows it."""
        if decision is Decision.DENY:
            return decision, Confirmation.NONE, reason
        if not action.target:
            return Decision.DENY, Confirmation.NONE, "cluster write with an unknown kube context"
        if (
            PRODUCTION.search(action.target)
            and not self._config.security.allow_production_cluster_writes
        ):
            return (
                Decision.DENY,
                Confirmation.NONE,
                f"production-looking kube context {action.target!r} "
                "(security.allow_production_cluster_writes = false)",
            )
        return Decision.ASK, Confirmation.HARD, f"cluster write to {action.target}"

    def _chain_write(
        self, action: ProposedAction, decision: Decision, reason: str
    ) -> tuple[Decision, Confirmation, str]:
        """Signing is never automatic. `network.blockchain_rpc_write` is the ceiling (deny by
        default); below it a testnet transaction asks, a mainnet or unknown one asks with a hard
        confirmation naming the chain."""
        if decision is Decision.DENY:
            return decision, Confirmation.NONE, reason
        target = action.target or "mainnet:unknown"
        if target.startswith(("testnet:", "local:")):
            return Decision.ASK, Confirmation.NORMAL, f"transaction on {target}"
        return Decision.ASK, Confirmation.HARD, f"transaction on {target} (irreversible)"

    async def authorize(self, action: ProposedAction) -> PolicyVerdict:
        verdict = self.evaluate(action)
        if verdict.decision is Decision.ASK:
            verdict = await self._ask(action, verdict)
        if (
            self.pre_action_hook is not None
            and self._hook_depth == 0
            and verdict.decision is Decision.ALLOW
        ):
            # deny-only: the hook sees actions policy settled as ALLOW (however they got
            # there) and may bring one back down to DENY. It can never raise a DENY — there
            # is no code path from a hook to anything but this branch.
            self._hook_depth += 1
            try:
                reason = await self.pre_action_hook(action)
            finally:
                self._hook_depth -= 1
            if reason:
                verdict = PolicyVerdict(
                    Decision.DENY,
                    action.action_class,
                    f"pre-action hook: {reason}",
                )
        for listener in self._listeners:
            listener(action, verdict)
        return verdict

    async def _ask(self, action: ProposedAction, verdict: PolicyVerdict) -> PolicyVerdict:
        approval = await self._approver.ask(action, verdict)
        if approval is Approval.UNAVAILABLE:
            return PolicyVerdict(
                Decision.DENY,
                action.action_class,
                f"needs approval and no one can be asked here ({verdict.reason}); "
                f"{_alternatives(action, verdict)}",
                network=action.network,
                approved_by="policy",
            )
        if approval is Approval.DENY:
            return PolicyVerdict(
                Decision.DENY,
                action.action_class,
                f"not approved ({verdict.reason})",
                network=action.network,
                approved_by="user",
            )
        if approval is Approval.SESSION and verdict.confirmation is Confirmation.NORMAL:
            self._session_approvals.add(action.approval_key())
        return PolicyVerdict(
            Decision.ALLOW,
            action.action_class,
            f"approved by user ({verdict.reason})",
            network=action.network,
            approved_by="user",
        )
