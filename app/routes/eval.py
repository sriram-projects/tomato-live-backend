"""Evaluation / test-hook routes gated by ENABLE_EVAL_HOOKS=true."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.config import is_eval_hooks_enabled
from app.database import get_db
from app.errors import AppError
from app.schemas import EvalActorsRequest, EvalActorsResponse
from app.services.eval_service import provision_eval_actors

router = APIRouter(prefix="/api/eval", tags=["Eval Hooks"])


def _require_eval_hooks_enabled() -> None:
    if not is_eval_hooks_enabled():
        raise AppError(
            404,
            "EVAL_HOOKS_DISABLED",
            "Eval hooks are disabled. Set ENABLE_EVAL_HOOKS=true to enable.",
        )


@router.post(
    "/actors",
    response_model=EvalActorsResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_require_eval_hooks_enabled)],
    summary="Provision test riders, restaurants, and customers near a coordinate",
)
def create_eval_actors(
    payload: EvalActorsRequest,
    db: Session = Depends(get_db),
) -> EvalActorsResponse:
    return provision_eval_actors(db=db, payload=payload)
