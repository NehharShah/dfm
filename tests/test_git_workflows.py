"""Git workflows with approvals (#26): clean switches after an approval, dirty trees refused
with non-destructive alternatives, nothing ever overwritten, and commits that can only happen
because the developer just asked for them — plus the classification/CLI surface that carries
these refusal words to whoever runs `dfm switch` / `dfm commit`."""

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dfm.cli.app import app
from dfm.config import DFMConfig
from dfm.policy import InteractiveApprover, Policy
from dfm.tools.errors import ToolError
from dfm.tools.git import GitTools
from tests.helpers import make_env

Git = Callable[..., str]


def kit(repo: Path, tmp_path: Path, answers: list[str] | None = None) -> tuple[GitTools, Git]:
    env = make_env(repo, tmp_path, session_id="w")
    approver = InteractiveApprover(
        input_fn=lambda _: next(iter(answers or ["y"])),
        is_tty=lambda: True,
    )
    policy = Policy(DFMConfig(), approver)
    from dfm.processes import ProcessManager, ProcessRegistry

    git_tools = GitTools(
        env, ProcessManager(ProcessRegistry(env.tmp / "p")), policy, proposed_by="user"
    )

    def run(*args: str) -> str:
        import subprocess

        out = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
        )
        return out.stdout

    return git_tools, run


@pytest.fixture
def two_branches(git_repo: Path, git: Git) -> Path:
    git(git_repo, "branch", "feature")
    return git_repo


async def test_a_clean_switch_runs_after_the_approval(
    two_branches: Path,
    tmp_path: Path,
    git: Git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 1: the clean case works when the approving voice says yes…"""
    tools, _ = kit(two_branches, tmp_path, answers=["y"])
    assert (await tools.switch("feature", user_requested=True)) == "feature"
    assert (await tools.status()).branch == "feature"  # HEAD actually moved
    assert "feature" in git(two_branches, "branch", "--show-current")


async def test_a_permission_denial_lands_on_the_original_branch(
    two_branches: Path,
    tmp_path: Path,
    git: Git,  # type: ignore[no-untyped-def]
) -> None:
    """…and when it says no, nothing happened (acceptance: permission denial)."""
    tools, _ = kit(two_branches, tmp_path, answers=["n"])
    with pytest.raises(ToolError, match="policy denied"):
        await tools.switch("feature", user_requested=True)
    assert git(two_branches, "branch", "--show-current").strip() == "main"


async def test_a_dirty_tree_is_refused_with_safe_alternatives(
    git_repo: Path,
    tmp_path: Path,
    git: Git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 1 & 2: a dirty switch is blocked, names non-destructive ways forward, and
    changes nothing — the edit itself is still there, byte for byte."""
    (git_repo / "app.py").write_text("def add(a, b):\n    return a - b  # half-done\n")
    git(git_repo, "branch", "feature")
    tools, _ = kit(git_repo, tmp_path, answers=["y"])
    with pytest.raises(ToolError) as excinfo:
        await tools.switch("feature", user_requested=True)
    message = str(excinfo.value)
    assert "dfm commit" in message and "worktree" in message  # both alternatives offered
    assert "Nothing was changed" in message
    assert "half-done" in (git_repo / "app.py").read_text()  # the work is untouched
    assert git(git_repo, "branch", "--show-current").strip() == "main"


async def test_untracked_files_travel_with_the_switch(
    two_branches: Path,
    tmp_path: Path,
    git: Git,  # type: ignore[no-untyped-def]
) -> None:
    """An untracked note cannot be lost by switching: git carries it, and we verify it."""
    (two_branches / "NOTES.md").write_text("scratch\n")
    tools, _ = kit(two_branches, tmp_path, answers=["y"])
    assert (await tools.switch("feature", user_requested=True)) == "feature"
    assert (two_branches / "NOTES.md").read_text() == "scratch\n"


async def test_an_unfinished_merge_blocks_the_switch(
    git_repo: Path,
    tmp_path: Path,
    git: Git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 5: conflicts (here, an in-progress merge carrying them) refuse with the
    operation named, before any ref moves."""
    import subprocess

    git(git_repo, "checkout", "-qb", "feature")  # from the shared base…
    (git_repo / "app.py").write_text("def add(a, b):\n    return a - b  # feature version\n")
    git(git_repo, "commit", "-am", "feature diverges")
    git(git_repo, "checkout", "-q", "main")  # …while main diverges the other way
    (git_repo / "app.py").write_text("def add(a, b):\n    return a - b  # main version\n")
    git(git_repo, "commit", "-am", "main diverges")
    merging = subprocess.run(
        ["git", "-C", str(git_repo), "merge", "feature"], capture_output=True, text=True
    )
    assert merging.returncode != 0 and "CONFLICT" in (merging.stdout + merging.stderr)

    tools, _ = kit(git_repo, tmp_path, answers=["y"])
    with pytest.raises(ToolError, match="merge in progress"):
        await tools.switch("feature", user_requested=True)
    # and HEAD never moved
    assert git(git_repo, "branch", "--show-current").strip() == "main"


async def test_detached_head_reads_clean_and_switches_back(
    two_branches: Path,
    tmp_path: Path,
    git: Git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 5: detached HEAD is recognised and a switch gets back on a branch."""
    sha = git(two_branches, "rev-parse", "HEAD").strip()
    import subprocess

    subprocess.run(["git", "-C", str(two_branches), "checkout", "-q", "--detach", sha], check=True)
    tools, _ = kit(two_branches, tmp_path, answers=["y"])
    assert (await tools.status()).detached
    assert (await tools.switch("feature", user_requested=True)) == "feature"
    assert not (await tools.status()).detached


async def test_commit_needs_the_developer_and_the_approval(
    git_repo: Path,
    tmp_path: Path,
    git: Git,  # type: ignore[no-untyped-def]
) -> None:
    """Acceptance 3: an explicitly authorised local commit; without either gate, nothing."""
    tools, _ = kit(git_repo, tmp_path, answers=["n"])  # staged below by tests
    (git_repo / "app.py").write_text("def add(a, b):\n    return a + b  # recorded\n")
    git(git_repo, "add", "app.py")

    with pytest.raises(ToolError, match="only when you ask"):
        await tools.commit("whatever", user_requested=False)  # the gate first

    with pytest.raises(ToolError, match="policy denied"):
        await tools.commit("typed nothing as yes", user_requested=True)
    assert "commit" not in git(git_repo, "log", "--oneline", "-n", "3")

    tools_yes, _ = kit(git_repo, tmp_path, answers=["y"])
    sha = await tools_yes.commit("record the fix", user_requested=True)
    assert sha in git(git_repo, "rev-parse", "HEAD")
    assert "record the fix" in git(git_repo, "log", "--format=%s", "-n", "1")


def test_the_cli_refuses_in_a_non_interactive_terminal(two_branches: Path, home: Path) -> None:
    """Acceptance 4: with nobody to approve, both commands fail closed and say why."""
    runner = CliRunner()
    switch_result = runner.invoke(app, ["switch", "feature", "--repo", str(two_branches)])
    assert switch_result.exit_code == 1
    printed = switch_result.output
    assert "approv" in printed.lower() or "policy" in printed.lower()
    commit_result = runner.invoke(app, ["commit", "-m", "x", "--repo", str(two_branches)])
    assert commit_result.exit_code == 1
