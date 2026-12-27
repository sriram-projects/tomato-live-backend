"""M6 Payment Webhook HMAC-SHA256 verification and idempotent order transition."""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.cache import cache
from app.config import settings
from app.errors import AppError
from app.models import Order, OrderStatus, OrderStatusEvent, ProcessedWebhook
from app.schemas import PaymentWebhookRequest, PaymentWebhookResponse
from app.services.tracking_service import publish_order_update


def _get_webhook_secret() -> str:
    return os.getenv("PAYMENT_WEBHOOK_SECRET", settings.payment_webhook_secret)


def verify_webhook_signature(raw_body: bytes, signature_header: str | None) -> int:
    """Verify X-Signature: t=<unix_seconds>,v1=<hex HMAC-SHA256(secret, '<t>.<raw body>')>."""
    if not signature_header or not signature_header.strip():
        raise AppError(401, "INVALID_SIGNATURE", "Missing X-Signature header.")

    parts: dict[str, str] = {}
    for segment in signature_header.split(","):
        if "=" not in segment:
            continue
        key, val = segment.split("=", 1)
        parts[key.strip()] = val.strip()

    t_str = parts.get("t")
    v1_sig = parts.get("v1")
    if not t_str or not v1_sig:
        raise AppError(
            401,
            "INVALID_SIGNATURE",
            "Malformed X-Signature header. Expected 't=<unix_seconds>,v1=<hmac_hex>'.",
        )

    try:
        timestamp = int(t_str)
    except ValueError as exc:
        raise AppError(401, "INVALID_SIGNATURE", "Invalid signature timestamp.") from exc

    tolerance = settings.payment_webhook_tolerance_seconds
    if tolerance > 0 and abs(int(time.time()) - timestamp) > tolerance:
        raise AppError(401, "SIGNATURE_EXPIRED", "Webhook signature timestamp is outside tolerance.")

    secret = _get_webhook_secret().encode("utf-8")
    signed_payload = f"{t_str}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(secret, signed_payload, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_sig, v1_sig.lower()):
        raise AppError(401, "INVALID_SIGNATURE", "Webhook signature verification failed.")

    return timestamp


def process_payment_webhook(
    db: Session, payload: PaymentWebhookRequest
) -> PaymentWebhookResponse:
    """Process a verified payment webhook idempotently and transition PLACED -> ACCEPTED."""
    event_id = payload.id.strip()
    order_id = payload.data.order_id.strip()
    transitioned = False

    with cache.lock(f"webhook:{event_id}", timeout=10.0):
        with cache.lock(f"order:status:{order_id}", timeout=10.0):
            # Reject replayed webhook event IDs
            if db.get(ProcessedWebhook, event_id) is not None:
                raise AppError(
                    409,
                    "DUPLICATE_WEBHOOK_EVENT",
                    f"Webhook event '{event_id}' has already been processed.",
                )

            order = db.get(Order, order_id)
            if order is None:
                raise AppError(404, "ORDER_NOT_FOUND", f"Order '{order_id}' not found.")

            now = datetime.now(timezone.utc)
            db.add(
                ProcessedWebhook(
                    event_id=event_id,
                    event_type=payload.type,
                    order_id=order.id,
                    processed_at=now,
                )
            )

            # Only transition PLACED -> ACCEPTED after payment.succeeded
            if payload.type == "payment.succeeded":
                order.payment_status = "PAID"
                if order.status == OrderStatus.PLACED.value:
                    order.status = OrderStatus.ACCEPTED.value
                    order.updated_at = now
                    db.add(
                        OrderStatusEvent(
                            order_id=order.id,
                            from_status=OrderStatus.PLACED.value,
                            to_status=OrderStatus.ACCEPTED.value,
                            actor_id=None,
                            reason=f"Payment succeeded (event={event_id}, amount={payload.data.amount})",
                        )
                    )
                    transitioned = True
            elif payload.type == "payment.failed":
                order.payment_status = "FAILED"
                order.updated_at = now

            try:
                db.commit()
            except IntegrityError as exc:
                db.rollback()
                raise AppError(
                    409,
                    "DUPLICATE_WEBHOOK_EVENT",
                    f"Webhook event '{event_id}' has already been processed.",
                ) from exc

            db.refresh(order)

    if transitioned:
        publish_order_update(db, order)

    return PaymentWebhookResponse(
        received=True,
        event_id=event_id,
        order_id=order.id,
        order_status=OrderStatus(order.status),
        payment_status=order.payment_status,
    )
