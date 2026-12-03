"""`dfm models`: local coding models on this machine (discover, recommend, choose, evaluate)."""

import asyncio
import json
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
from rich.table import Table

from dfm.cli.common import console
from dfm.config import load_config, state_dirs
from dfm.config.writer import set_user_value
from dfm.models.mlx.discovery import ModelCandidate, choose, default_roots, discover, usable
from dfm.models.resources import ModelResourceManager

models_app = typer.Typer(help="Local MLX coding models: what is here, what fits, which DFM uses.")


def _candidates() -> list[ModelCandidate]:
    return discover(default_roots(data_dir=state_dirs().data))


def _find(name_or_path: str, candidates: list[ModelCandidate]) -> ModelCandidate | None:
    path = Path(name_or_path).expanduser()
    for c in candidates:
        if c.path == path or c.path.resolve() == path.resolve():
            return c
    matches = [c for c in candidates if name_or_path.lower() in c.name.lower()]
    return matches[0] if len(matches) == 1 else None


@models_app.callback(invoke_without_command=True)
def list_models(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """List local models with size, memory need at the configured context, and fit."""
    if ctx.invoked_subcommand is not None:
        return
    config = load_config(None).config
    context = config.models.primary.context
    resources = ModelResourceManager()
    budget = resources.budget_gb()
    roles = {config.models.primary.model: "primary", config.models.fallback.model: "small"}
    rows: list[dict[str, Any]] = []
    for c in _candidates():
        role = roles.get(str(c.path), "")
        if (
            str(c.path) == config.models.primary.model
            and str(c.path) == config.models.fallback.model
        ):
            role = "primary+small"
        rows.append(
            {
                "name": c.name,
                "path": str(c.path),
                "type": c.model_type,
                "quant": f"{c.quant_bits}-bit {c.quant_mode or ''}".strip()
                if c.quant_bits
                else (c.quant_mode or "-"),
                "size_gb": round(c.size_gb, 1),
                "memory_gb": round(c.memory_gb(context), 1),
                "moe": f"{c.active_experts}/{c.experts}" if c.experts else "",
                "usable": usable(c),
                "fits_now": c.memory_gb(context) <= budget,
                "role": role,
            }
        )
    if as_json:
        typer.echo(
            json.dumps(
                {"budget_gb": round(budget, 1), "context": context, "models": rows}, indent=2
            )
        )
        return
    if not rows:
        console.print(
            "No local MLX models found (Hugging Face cache, LM Studio, DFM models dir). Run `dfm setup`."
        )
        return
    table = Table(box=None)
    for column in (
        "name",
        "type",
        "quant",
        "size GB",
        f"mem@{context // 1024}k",
        "MoE",
        "usable",
        "fits now",
        "role",
    ):
        table.add_column(
            column, no_wrap=True, min_width=14 if column == "name" else None, overflow="fold"
        )
    for r in rows:
        table.add_row(
            r["name"],
            r["type"],
            r["quant"],
            str(r["size_gb"]),
            str(r["memory_gb"]),
            r["moe"],
            "yes" if r["usable"] else "no",
            "yes" if r["fits_now"] else "no",
            r["role"],
        )
    console.print(table)
    console.print(f"[dim]memory budget now: {budget:.1f} GB (available minus headroom)[/dim]")


@models_app.command("recommend")
def recommend(
    apply: Annotated[bool, typer.Option("--apply", help="Write the choice to the config.")] = False,
) -> None:
    """Pick dfm-primary (largest that fits) and dfm-small for this machine."""
    config = load_config(None).config
    resources = ModelResourceManager()
    budget = resources.budget_gb()
    primary, small = choose(_candidates(), budget, config.models.primary.context)
    if primary is None or small is None:
        console.print(
            f"No usable local model fits {budget:.1f} GB at context {config.models.primary.context}."
        )
        raise typer.Exit(1)
    console.print(
        f"dfm-primary: {primary.describe()} (~{primary.memory_gb(config.models.primary.context):.1f} GB)"
    )
    console.print(f"dfm-small:   {small.describe()}")
    if apply:
        set_user_value("models.primary.model", str(primary.path))
        path = set_user_value("models.fallback.model", str(small.path))
        console.print(f"written to {path}")


@models_app.command("use")
def use(
    role: Annotated[Literal["primary", "small"], typer.Argument(help="primary or small")],
    model: Annotated[str, typer.Argument(help="Name (substring) or path from `dfm models`.")],
) -> None:
    """Choose which local model DFM uses for a role."""
    candidate = _find(model, _candidates())
    if candidate is None:
        console.print(f"No unique local model matches {model!r}; see `dfm models`.")
        raise typer.Exit(1)
    if not usable(candidate):
        console.print(
            f"{candidate.name} is not usable with the installed mlx-lm (type {candidate.model_type})."
        )
        raise typer.Exit(1)
    key = "models.primary.model" if role == "primary" else "models.fallback.model"
    path = set_user_value(key, str(candidate.path))
    console.print(f"dfm-{role} = {candidate.name}  ({path})")


@models_app.command("use")
def use_model(
    name: Annotated[str, typer.Argument(help="Model name (endpoint id) or a local weights path.")],
    at: Annotated[
        str | None,
        typer.Option(
            "--at",
            help="A loopback base URL (http://127.0.0.1:PORT/v1): also sets provider=openai_compatible.",
        ),
    ] = None,
) -> None:
    """Switch the primary model: one config line, never a provider escape."""
    from dfm.config import load_config

    load_config(None)  # a broken user config is an error, not something to overwrite silently
    if at is not None:
        from dfm.models.openai_compat import validate_loopback_url

        try:
            validate_loopback_url(at)
        except ValueError as exc:
            console.print(f"[red]error:[/red] {exc}")
            raise typer.Exit(1) from exc
        set_user_value("models.primary.provider", "openai_compatible")
        set_user_value("models.primary.base_url", at)
    set_user_value("models.primary.model", name)
    shown = f"{name}" + (f" at {at}" if at else " (local weights)")
    console.print(f"primary coder is now {shown}")


@models_app.command("calibrate")
def calibrate_model(
    model: Annotated[
        str,
        typer.Argument(
            help="Configured model name (use the exact string in your config), or a weights path."
        ),
    ],
    repeat: Annotated[int, typer.Option("--repeat", help="Benchmark repeats per task (1).")] = 1,
    tasks: Annotated[
        str | None,
        typer.Option("--tasks", help="Comma-separated fixture ids (default: a fixed set)."),
    ] = None,
    save: Annotated[
        bool, typer.Option("--save/--no-save", help="Write the local profile (default yes).")
    ] = True,
) -> None:
    """Run the short fixed benchmark and write this model's local harness profile.

    A profile may only be below the shipped defaults, never above them. Nothing downloads
    anything here: the model must already be a configured endpoint or weights on disk."""
    import asyncio

    from dfm.config import DFMConfig
    from dfm.execution import ExecutionEnvironment
    from dfm.models.base import ModelUnavailable
    from dfm.models.calibrate import DEFAULT_TASKS, calibrate, write
    from dfm.models.mlx.model import LocalModelSpec, MLXModel

    config = load_config(None).config
    slot = config.models.primary
    env = ExecutionEnvironment.create(Path.cwd(), DFMConfig(), session_id="models-calibrate")
    try:
        if slot.provider == "openai_compatible" and model in {"primary", slot.model}:
            if not slot.base_url:
                raise ModelUnavailable(
                    "openai_compatible has no base_url; `dfm models use ... --at <loopback url>`"
                )
            from dfm.models.openai_compat import OpenAICompatibleModel, lookup_catalog

            entry, _matched = lookup_catalog(slot.model)
            target = OpenAICompatibleModel(
                "dfm-primary",
                base_url=slot.base_url,
                model=slot.model,
                api_key=slot.api_key,
                timeout_s=float(slot.timeout_s),
                native_tools=entry.native_tools,
                thinking=entry.thinking,
                context=min(entry.context, slot.context),
            )
        else:
            found = _find(model, _candidates())
            if found is None:
                console.print(
                    f"[red]error:[/red] no local model matches {model!r}. DFM never "
                    "downloads weights; install weights or configure a loopback endpoint."
                )
                raise typer.Exit(1)
            target = MLXModel(
                LocalModelSpec("small", found.path, found.name, context=16384),
                env,
                resources=ModelResourceManager(),
            )
        chosen = tuple(name.strip() for name in tasks.split(",")) if tasks else DEFAULT_TASKS
        try:
            result = asyncio.run(
                calibrate(target, tasks=chosen, repeat=repeat)  # type: ignore[arg-type]
            )
        except Exception as exc:
            console.print(f"[red]error:[/red] {exc}")
            raise typer.Exit(1) from exc
        result.profile.model = model if model != "primary" else str(slot.model)
        path = write(result.profile, state_dirs()) if save else None
        for line in result.report:
            console.print(line)
        if path is not None:
            console.print(f"profile written to {path}")
    finally:
        env.close()


@models_app.command("eval")
def evaluate_model(
    model: Annotated[str, typer.Argument(help="Name or path from `dfm models`.")],
    repeat: Annotated[
        int,
        typer.Option("--repeat", help="Times to run the 3-task check; means are reported (3)."),
    ] = 3,
) -> None:
    """Load a model and run DFM's three-task coding check (local, offline, reproduced)."""
    from dfm.config import DFMConfig
    from dfm.execution import ExecutionEnvironment
    from dfm.models.mlx.evaluate import evaluate, report
    from dfm.models.mlx.model import LocalModelSpec, MLXModel

    candidate = _find(model, _candidates())
    if candidate is None:
        console.print(f"No unique local model matches {model!r}.")
        raise typer.Exit(1)
    env = ExecutionEnvironment.create(Path.cwd(), DFMConfig(), session_id="models-eval")
    spec = LocalModelSpec("small", candidate.path, candidate.name, context=16384)
    results = [
        asyncio.run(evaluate(MLXModel(spec, env, resources=ModelResourceManager())))
        for _ in range(max(1, repeat))
    ]
    env.close()
    console.print(f"{results[0].model}")
    for line in report(results):
        console.print(line)
    if all(r.failed and not r.passed for r in results):
        raise typer.Exit(1)  # nothing worked, in any run: say so with the exit code
