"""M2 Order creation, retrieval, and state-machine transition routes."""

from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.auth import get_current_actor, require_roles
from app.database import get_db
from app.models import Actor, OrderStatus, Role
from app.schemas import OrderCreateRequest, OrderOut, OrderStatusUpdateRequest
from app.services import order_service
from app.services.tracking_service import build_tracking_payload, tracking_hub

router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.post(
    "",
    response_model=OrderOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create an order (requires Idempotency-Key header)",
)
def create_order(
    payload: OrderCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    actor: Actor = Depends(require_roles(Role.CUSTOMER, Role.ADMIN)),
    db: Session = Depends(get_db),
) -> OrderOut:
    order, created = order_service.create_order(
        db=db,
        customer=actor,
        payload=payload,
        idempotency_key=idempotency_key,
    )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return OrderOut.model_validate(order)


@router.get(
    "/{order_id}",
    response_model=OrderOut,
    summary="Retrieve an order by ID",
)
def get_order(
    order_id: str,
    actor: Actor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> OrderOut:
    order = order_service.get_order_for_actor(db=db, order_id=order_id, actor=actor)
    return OrderOut.model_validate(order)


@router.post(
    "/{order_id}/status",
    response_model=OrderOut,
    summary="Transition an order to the next legal status",
)
def update_order_status(
    order_id: str,
    payload: OrderStatusUpdateRequest,
    actor: Actor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> OrderOut:
    order = order_service.transition_order_status(
        db=db,
        order_id=order_id,
        target_status=payload.status,
        actor=actor,
        reason=payload.reason,
    )
    return OrderOut.model_validate(order)


@router.get(
    "/{order_id}/track",
    summary="Stream real-time order status, rider location, and ETA via SSE",
)
async def track_order(
    order_id: str,
    request: Request,
    actor: Actor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    order = order_service.get_order_for_actor(db=db, order_id=order_id, actor=actor)
    # Subscribe before reading snapshot so no concurrent update is missed
    queue = tracking_hub.subscribe(order.id)
    initial_payload = build_tracking_payload(db, order)
    terminal_statuses = {OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value}

    async def event_stream():
        try:
            # Emit current snapshot immediately on connect
            yield f"event: update\ndata: {json.dumps(initial_payload)}\n\n"
            if initial_payload["status"] in terminal_statuses:
                return

            while True:
                if await request.is_disconnected():
                    break
                try:
                    update = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    # Keep SSE connection alive across proxies
                    yield ": keepalive\n\n"
                    continue

                yield f"event: update\ndata: {json.dumps(update)}\n\n"
                if update.get("status") in terminal_statuses:
                    break
        finally:
            tracking_hub.unsubscribe(order.id, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
