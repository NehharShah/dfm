"""Sandbox modes, approval policy and command rules (issue #43).

Two knobs, one reviewer: what the sandbox allows (read-only / workspace-write / full) and
when a human is asked (ask / auto / never), plus a developer-only prefix-rules file whose
`allow` can never outrank the classifier (T16: destructive, privileged, UNKNOWN)."""

from __future__ import annotations

from types import SimpleNamespace

from dfm.config import DFMConfig
from dfm.config.model import CommandRule, SecuritySettings
from dfm.policy import Decision, Policy
from dfm.policy.types import ActionClass, Confirmation, ProposedAction
from dfm.tools.shell.classify import ActionClass as A
from dfm.tools.shell.classify import classify


def policy_with(*rules: CommandRule, **security: object) -> Policy:
    section = SecuritySettings(
        **{  # type: ignore[arg-type]
            "command_rules": list(rules),
            **security,
        }
    )
    config = DFMConfig().model_copy(update={"security": section})
    return Policy(config)


def actions_of(command: str) -> list[ProposedAction]:
    return classify(command).to_actions("agent")


async def test_a_rule_cannot_allow_destructive_privileged_or_unknown() -> None:
    """Acceptance 1: a blanket `allow` rule still cannot carry destructive, privileged or
    UNKNOWN work over the line (the classifier stays the reviewer — T16)."""
    # evaluate() reads the matrix itself; authorize() would only restate the non-interactive
    # collapse underneath it for anything that still asks
    policy = policy_with(CommandRule(prefix="", decision="allow"))
    destructive = actions_of("rm -rf build")
    assert destructive[0].action_class is A.DESTRUCTIVE
    privileged = actions_of("sudo rm -rf /")
    assert privileged[0].action_class is A.PRIVILEGED
    unknown = actions_of("frobnicate-the-cache --wipe")
    assert unknown[0].action_class is A.UNKNOWN
    for command in ("rm -rf build", "sudo rm -rf /", "frobnicate-the-cache --wipe"):
        verdicts = [policy.evaluate(part) for part in actions_of(command)]
        assert verdicts and all(v.decision is not Decision.ALLOW for v in verdicts), (
            command,
            verdicts,
        )
    # ... and what the rule file IS good for: matching a classified-safe action
    allowed = policy.evaluate(
        ProposedAction("shell", ActionClass.SAFE_READ, "grep pattern", "agent", command="grep x")
    )
    assert allowed.decision is Decision.ALLOW


async def test_rules_prompt_and_forbid_and_the_repo_cannot_add_them() -> None:
    """`prompt` raises an allow to an ask; `forbid` denies regardless of class; the file
    itself lives in developer config (repo layer refuses: see the configs suite param)."""
    prompt = policy_with(CommandRule(prefix="git status", decision="prompt")).evaluate(
        ProposedAction("shell", ActionClass.SAFE_READ, "git status", "agent", command="git status")
    )
    assert prompt.decision is Decision.ASK and "command rule: prompt" in prompt.reason

    forbid = policy_with(CommandRule(prefix="git", decision="forbid")).evaluate(
        ProposedAction("shell", ActionClass.SAFE_READ, "git status", "agent", command="git status")
    )
    assert forbid.decision is Decision.DENY and "forbid" in forbid.reason

    # acceptance 2: the parametrized repo refusal carries `[security] command_rules = ...`
    # (tests/test_config.py) and the allowlist whole-story test pins every key a repo MAY
    # set — command_rules, sandbox_mode and approval_policy are not among them
    from dfm.config.loader import _repo_may_set  # pyright: ignore[reportPrivateUsage]

    assert not _repo_may_set("security.command_rules")
    assert not _repo_may_set("security.sandbox_mode")
    assert not _repo_may_set("security.approval_policy")


async def test_read_only_and_full_modes_and_approval_policy() -> None:
    """The two knobs clamp decisions from opposite ends, and approval policy applies last."""
    read_only = policy_with(sandbox_mode="read-only")
    write_action = ProposedAction("fs", ActionClass.LOCAL_STATE_CHANGE, "patch a file", "agent")
    verdict = read_only.evaluate(write_action)
    assert verdict.decision is Decision.DENY and "read-only" in verdict.reason
    read_action = ProposedAction(
        "shell", ActionClass.SAFE_READ, "cat x", "agent", command="cat README"
    )
    verdict = read_only.evaluate(read_action)
    assert verdict.decision is not Decision.DENY  # reads keep their own class standing
    assert "read-only" not in verdict.reason

    full = policy_with(sandbox_mode="full")
    verdict = full.evaluate(
        ProposedAction("shell", ActionClass.SAFE_READ, "cat x", "agent", command="cat README")
    )
    assert verdict.decision is not Decision.DENY  # reads stay untouched by full
    verdict = full.evaluate(write_action)
    assert verdict.decision is Decision.ASK and verdict.confirmation is Confirmation.HARD

    never = policy_with(approval_policy="never")
    verdict = never.evaluate(write_action)
    assert verdict.decision is Decision.DENY and verdict.reason == "approval policy: never"

    auto = policy_with(approval_policy="auto")
    verdict = auto.evaluate(
        ProposedAction("shell", ActionClass.SAFE_LOCAL, "cd /tmp", "agent", command="cd /tmp")
    )
    assert verdict.decision is Decision.ALLOW  # classified-safe: no friction introduced
    # the reachable auto gate: untrusted promoted a SAFE_BUILD to ASK and `auto` must NOT
    # resurrect it - the reviewer is the classification, not the proximity
    promoted = auto.evaluate(
        ProposedAction(
            "shell", ActionClass.SAFE_BUILD, "run make", "untrusted:repo", command="make"
        )
    )
    assert promoted.decision is Decision.ASK and "untrusted" in promoted.reason
    # ...and "auto" is not "always": non-safe classes keep the ASK path
    verdict = auto.evaluate(write_action)
    assert verdict.decision is Decision.ASK


def test_mode_changes_reach_the_trace_and_the_status_line() -> None:
    """Acceptance 3: setting a mode records `security_mode`, and the UI says both knobs."""

    from dfm.orchestration.runtime import Runtime

    class FakeRT:
        def __init__(self) -> None:
            self.policy = SimpleNamespace(sandbox_mode="workspace-write", approval_policy="ask")
            self.events: list[tuple[str, dict]] = []

        def event(self, kind: str, **payload: object) -> None:
            self.events.append((kind, payload))

        def set_security_modes(self, **kwargs: object) -> None:  # the real method's body
            Runtime.set_security_modes(self, **kwargs)  # type: ignore[arg-type]

    class FakeDisplay:
        def __init__(self) -> None:
            self.lines: list[str] = []

        def line(self, text: str) -> None:
            self.lines.append(text)

    rt = FakeRT()
    Runtime.set_security_modes(rt, mode="read-only")  # type: ignore[arg-type]
    kind, payload = rt.events[-1]
    assert kind == "security_mode"
    assert payload == {"mode": "read-only", "approval": "ask"}

    from dfm.interactive.session import InteractiveSession

    display = FakeDisplay()
    fake = SimpleNamespace(rt=rt, display=display)  # type: ignore[arg-type]
    InteractiveSession.cycle_mode(fake)  # type: ignore[arg-type]  # method body, unbound
    assert rt.policy.sandbox_mode == "workspace-write"  # cycled read-only -> workspace-write
    assert any("traced" in line and "approval" in line for line in display.lines)

    # /status renders the mode line (same fakes the method reads)
    rt_status = SimpleNamespace(
        session=SimpleNamespace(id="s1"),
        repo="/tmp/repo",
        loaded=SimpleNamespace(
            config=SimpleNamespace(
                models=SimpleNamespace(
                    primary=SimpleNamespace(model=""),
                    fallback=SimpleNamespace(model=""),
                )
            )
        ),
        pool=SimpleNamespace(apple=None, primary=None, small=None),
        env=SimpleNamespace(network=SimpleNamespace(value="offline")),
        policy=rt.policy,
    )
    status_display = FakeDisplay()
    status = SimpleNamespace(rt=rt_status, turns=[], display=status_display)
    InteractiveSession.show_status(status)  # type: ignore[arg-type]
    assert any("sandbox mode: workspace-write" in line for line in status_display.lines)
    assert any("approval: ask" in line for line in status_display.lines)

    # the registry carries the event with both string fields (schema in test_protocol)
    from dfm.sessions.protocol import EVENT_FIELDS

    assert EVENT_FIELDS["security_mode"] == {"mode": str, "approval": str}
