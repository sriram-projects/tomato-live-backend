"""M7 Grounded AI Support route."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth import get_current_actor
from app.database import get_db
from app.models import Actor
from app.schemas import SupportAskRequest, SupportAskResponse
from app.services import order_service
from app.services.support_service import answer_support_question

router = APIRouter(prefix="/api/support", tags=["AI Support"])


@router.post(
    "/ask",
    response_model=SupportAskResponse,
    summary="Ask grounded order support questions backed by live DB & rider state",
)
def ask_support(
    payload: SupportAskRequest,
    actor: Actor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> SupportAskResponse:
    order = order_service.get_order_for_actor(db=db, order_id=payload.order_id, actor=actor)
    return answer_support_question(db=db, order=order, question=payload.question)
