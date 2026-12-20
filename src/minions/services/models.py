"""The model and effort of a ticket and of each of its stages (AO-10), over the office's choice in Settings › AI."""

from __future__ import annotations

import json
from typing import Any

from minions.domain.cli_agents import profile_of
from minions.domain.run import split_model

EFFORTS = ("low", "medium", "high", "xhigh", "max")
REVIEWER = "reviewer"  # the key of review and cross-check runs in Settings › AI › Model theo stage


def clean_choice(model: str | None, effort: str | None) -> dict[str, str]:
    """A model and effort as people sent them; {} = nothing chosen (follow the next level).

    Raises:
        ValueError: an effort without a model, or an effort the office does not know.
    """
    model = (model or "").strip()
    effort = (effort or "").strip()
    if effort and effort not in EFFORTS:
        raise ValueError(f"Effort: {', '.join(EFFORTS)}")
    if not model:
        if effort:
            raise ValueError("Chọn model")
        return {}
    return {"model": model, "effort": effort} if effort else {"model": model}


def ticket_models(models_json: str | None) -> dict[str, Any]:
    """{"model", "effort", "stages": {stage: {"model", "effort"}}} of a ticket; {} when it sets nothing."""
    try:
        data = json.loads(models_json or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def with_choice(models: dict[str, Any], stage: str | None, choice: dict[str, str], stages: list[str]) -> dict[str, Any]:
    """`models` with the choice of the ticket (stage None) or of one stage replaced; an empty choice removes it.

    Raises:
        ValueError: the stage is not in the ticket's workflow.
    """
    if stage is not None and stage not in stages:
        raise ValueError(f"Không có bước '{stage}' trong quy trình của ticket (có: {', '.join(stages)})")
    per_stage = dict(models.get("stages") or {})
    if stage is None:
        updated: dict[str, Any] = dict(choice)
    else:
        updated = {k: v for k, v in models.items() if k != "stages"}
        if choice:
            per_stage[stage] = choice
        else:
            per_stage.pop(stage, None)
    if per_stage:
        updated["stages"] = per_stage
    return updated


def is_claude(model: str | None) -> bool:
    """A Claude model (or none): neither a CLI agent's nor a model provider's."""
    return profile_of(model) is None and not split_model(model)[0]


def with_stage_model(stage_model: str | None, fallbacks: list[str | None]) -> list[str | None]:
    """`fallbacks` (team > Settings › AI > …) with the office's model of the stage in front (AO-77 BR-1). A Claude stage
    model counts only when the level it overrides is Claude too, so the default Sonnet never moves an office on a CLI
    agent or a model provider to Claude; any other stage model was set on purpose and always counts (AO-101 R-3)."""
    following = next((m for m in fallbacks if m), "")
    counts = not is_claude(stage_model) or is_claude(following)
    return [stage_model if counts else None, *fallbacks]


def pick_model(models: dict[str, Any], stage: str, fallbacks: list[str | None]) -> str:
    """The model of a turn of `stage`: the stage's, the ticket's, then the first of `fallbacks` that is set (team >
    Settings › AI > actor > position > default)."""
    own = (models.get("stages") or {}).get(stage) or {}
    for model in (own.get("model"), models.get("model"), *fallbacks):
        if model:
            return model
    return ""


def reviewer_model(models_json: str | None, stage_models: dict[str, str], fallbacks: list[str | None]) -> str:
    """The model of a review or cross-check run of a ticket: the ticket's choice, the office's model for "reviewer",
    then `fallbacks` (AO-77 AC-8)."""
    return pick_model(ticket_models(models_json), REVIEWER, with_stage_model(stage_models.get(REVIEWER), fallbacks))


def pick_effort(models: dict[str, Any], stage: str, office_effort: str | None) -> str | None:
    """The effort of a turn of `stage`: the stage's, the ticket's, then the office's (Settings › AI)."""
    own = (models.get("stages") or {}).get(stage) or {}
    return own.get("effort") or models.get("effort") or office_effort
