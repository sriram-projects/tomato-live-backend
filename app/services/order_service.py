"""Order creation (with idempotency), retrieval, and state-machine transitions."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.cache import cache
from app.errors import AppError
from app.models import Actor, Order, OrderStatus, OrderStatusEvent, Role
from app.schemas import OrderCreateRequest
from app.services.dispatch_service import dispatch_worker
from app.services.state_machine import validate_transition
from app.services.tracking_service import publish_order_update

IDEMPOTENCY_TTL_SECONDS = 86_400


def _load_order(db: Session, order_id: str) -> Order | None:
    stmt = (
        select(Order)
        .options(selectinload(Order.events))
        .where(Order.id == order_id)
    )
    return db.execute(stmt).scalar_one_or_none()


def _find_by_idempotency_key(
    db: Session, customer_id: str, idempotency_key: str
) -> Order | None:
    stmt = (
        select(Order)
        .options(selectinload(Order.events))
        .where(
            Order.customer_id == customer_id,
            Order.idempotency_key == idempotency_key,
        )
    )
    return db.execute(stmt).scalar_one_or_none()


def create_order(
    db: Session,
    customer: Actor,
    payload: OrderCreateRequest,
    idempotency_key: str | None,
) -> tuple[Order, bool]:
    """Create a new order idempotently.

    Returns (order, created) where created=False on an idempotent retry.
    """
    if not idempotency_key or not idempotency_key.strip():
        raise AppError(
            400,
            "MISSING_IDEMPOTENCY_KEY",
            "Header 'Idempotency-Key' is required when creating an order.",
        )

    clean_key = idempotency_key.strip()
    cache_key = f"idempotency:order:{customer.id}:{clean_key}"

    with cache.lock(cache_key, timeout=10.0):
        # 1. Fast path via Redis / in-memory cache
        cached_order_id = cache.get(cache_key)
        if cached_order_id:
            existing = _load_order(db, cached_order_id)
            if existing is not None:
                return existing, False

        # 2. Authoritative DB check (handles cache eviction / restart)
        existing = _find_by_idempotency_key(db, customer.id, clean_key)
        if existing is not None:
            cache.set(cache_key, existing.id, ex=IDEMPOTENCY_TTL_SECONDS)
            return existing, False

        # 3. Validate target restaurant exists
        restaurant = db.get(Actor, payload.restaurant_id)
        if restaurant is None or restaurant.role != Role.RESTAURANT.value:
            raise AppError(
                404,
                "RESTAURANT_NOT_FOUND",
                f"Restaurant '{payload.restaurant_id}' does not exist.",
            )

        # 4. Compute authoritative order total
        items_data = [item.model_dump() for item in payload.items]
        if items_data:
            total = round(
                sum(i["quantity"] * i["unit_price"] for i in items_data), 2
            )
        else:
            total = round(float(payload.total or 0.0), 2)

        order = Order(
            customer_id=customer.id,
            restaurant_id=restaurant.id,
            status=OrderStatus.PLACED.value,
            items=items_data,
            total=total,
            dropoff_lat=payload.dropoff_lat if payload.dropoff_lat is not None else customer.lat,
            dropoff_lng=payload.dropoff_lng if payload.dropoff_lng is not None else customer.lng,
            notes=payload.notes,
            idempotency_key=clean_key,
        )
        db.add(order)
        db.flush()

        db.add(
            OrderStatusEvent(
                order_id=order.id,
                from_status=None,
                to_status=OrderStatus.PLACED.value,
                actor_id=customer.id,
                reason="Order placed",
            )
        )

        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = _find_by_idempotency_key(db, customer.id, clean_key)
            if existing is not None:
                cache.set(cache_key, existing.id, ex=IDEMPOTENCY_TTL_SECONDS)
                return existing, False
            raise

        cache.set(cache_key, order.id, ex=IDEMPOTENCY_TTL_SECONDS)
        created_order = _load_order(db, order.id)
        assert created_order is not None
        return created_order, True


def get_order_for_actor(db: Session, order_id: str, actor: Actor) -> Order:
    """Fetch an order if the authenticated actor is authorized to view it."""
    order = _load_order(db, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", f"Order '{order_id}' not found.")

    role = Role(actor.role)
    if role == Role.ADMIN:
        return order
    if role == Role.CUSTOMER and order.customer_id == actor.id:
        return order
    if role == Role.RESTAURANT and order.restaurant_id == actor.id:
        return order
    if role == Role.RIDER and (
        order.rider_id == actor.id
        or (order.rider_id is None and order.status == OrderStatus.READY.value)
    ):
        return order

    raise AppError(403, "FORBIDDEN", "You do not have access to this order.")


def transition_order_status(
    db: Session,
    order_id: str,
    target_status: OrderStatus,
    actor: Actor,
    reason: str | None = None,
) -> Order:
    """Validate and apply a strict state-machine transition on an order."""
    with cache.lock(f"order:status:{order_id}", timeout=10.0):
        order = _load_order(db, order_id)
        if order is None:
            raise AppError(404, "ORDER_NOT_FOUND", f"Order '{order_id}' not found.")

        current_status = OrderStatus(order.status)
        actor_role = Role(actor.role)

        # 1. Enforce strict state transition graph (409) and role rules (403)
        validate_transition(current_status, target_status, actor_role)

        # 2. Enforce actor ownership / assignment scope
        if actor_role == Role.CUSTOMER and order.customer_id != actor.id:
            raise AppError(403, "FORBIDDEN", "Customers can only update their own orders.")
        if actor_role == Role.RESTAURANT and order.restaurant_id != actor.id:
            raise AppError(
                403, "FORBIDDEN", "Restaurants can only update orders assigned to them."
            )
        if actor_role == Role.RIDER:
            if order.rider_id is None and target_status == OrderStatus.PICKED_UP:
                order.rider_id = actor.id
            elif order.rider_id != actor.id:
                raise AppError(
                    403, "FORBIDDEN", "Riders can only update orders assigned to them."
                )

        # 3. Apply transition & persist audit event
        order.status = target_status.value
        order.updated_at = datetime.now(timezone.utc)
        db.add(
            OrderStatusEvent(
                order_id=order.id,
                from_status=current_status.value,
                to_status=target_status.value,
                actor_id=actor.id,
                reason=reason,
            )
        )
        db.commit()

        updated = _load_order(db, order.id)
        assert updated is not None

    # Push live status update to SSE subscribers
    publish_order_update(db, updated)

    # Enqueue async dispatch strictly outside the HTTP transaction (never dispatch inline)
    if target_status == OrderStatus.READY and updated.rider_id is None:
        dispatch_worker.enqueue_order(updated.id)

    return updated
