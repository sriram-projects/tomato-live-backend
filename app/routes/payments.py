"""M6 Payment webhook route with HMAC-SHA256 verification."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.database import get_db
from app.errors import AppError
from app.schemas import PaymentWebhookRequest, PaymentWebhookResponse
from app.services.payment_service import process_payment_webhook, verify_webhook_signature

router = APIRouter(prefix="/api/payments", tags=["Payments"])


@router.post(
    "/webhook",
    response_model=PaymentWebhookResponse,
    summary="Receive signed payment webhook events (HMAC-SHA256)",
)
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: Session = Depends(get_db),
) -> PaymentWebhookResponse:
    raw_body = await request.body()
    # 1. Verify HMAC-SHA256 over "<t>.<raw_body>" before trusting payload
    verify_webhook_signature(raw_body, x_signature)

    try:
        data = json.loads(raw_body.decode("utf-8"))
        payload = PaymentWebhookRequest.model_validate(data)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise AppError(422, "VALIDATION_ERROR", f"Invalid webhook payload: {exc}") from exc

    # 2. Idempotently process event & transition PLACED -> ACCEPTED on payment.succeeded
    return process_payment_webhook(db=db, payload=payload)
