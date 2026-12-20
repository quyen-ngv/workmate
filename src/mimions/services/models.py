"""The model and effort of a ticket and of each of its stages (AO-10), over the office's choice in Settings › AI."""

from __future__ import annotations

import json
from typing import Any

EFFORTS = ("low", "medium", "high", "xhigh", "max")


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


def pick_model(models: dict[str, Any], stage: str, fallbacks: list[str | None]) -> str:
    """The model of a turn of `stage`: the stage's, the ticket's, then the first of `fallbacks` that is set (team >
    Settings › AI > actor > position > default)."""
    own = (models.get("stages") or {}).get(stage) or {}
    for model in (own.get("model"), models.get("model"), *fallbacks):
        if model:
            return model
    return ""


def pick_effort(models: dict[str, Any], stage: str, office_effort: str | None) -> str | None:
    """The effort of a turn of `stage`: the stage's, the ticket's, then the office's (Settings › AI)."""
    own = (models.get("stages") or {}).get(stage) or {}
    return own.get("effort") or models.get("effort") or office_effort
