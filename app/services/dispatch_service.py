"""M4 Asynchronous Dispatch Queue, Background Worker, and Atomic Offer Acceptance."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.cache import cache
from app.config import settings
from app.database import SessionLocal
from app.errors import AppError
from app.models import Actor, OfferStatus, Order, OrderOffer, OrderStatus, Role
from app.services.location_service import location_store
from app.services.tracking_service import publish_order_update

logger = logging.getLogger(__name__)

REDIS_DISPATCH_QUEUE_KEY = "tomato:dispatch:queue"
ACTIVE_RIDER_ORDER_STATUSES = (OrderStatus.READY.value, OrderStatus.PICKED_UP.value)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize naive datetimes returned by SQLite to timezone-aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_postgres(db: Session) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


def _count_rider_active_orders(db: Session, rider_id: str) -> int:
    stmt = select(func.count(Order.id)).where(
        Order.rider_id == rider_id,
        Order.status.in_(ACTIVE_RIDER_ORDER_STATUSES),
    )
    return int(db.execute(stmt).scalar_one())


def _dispatch_order_sync(order_id: str) -> tuple[str, str, int] | None:
    """Find nearest online available rider and create a 30s offer.

    Returns (offer_id, order_id, ttl_seconds) if an offer was created, else None.
    """
    with cache.lock(f"dispatch:order:{order_id}", timeout=10.0):
        db = SessionLocal()
        try:
            order = db.get(Order, order_id)
            if order is None or order.status != OrderStatus.READY.value or order.rider_id is not None:
                return None

            now = _utcnow()

            # Check existing offers for this order
            existing_offers = (
                db.execute(select(OrderOffer).where(OrderOffer.order_id == order_id))
                .scalars()
                .all()
            )
            tried_riders: set[str] = set()
            for offer in existing_offers:
                tried_riders.add(offer.rider_id)
                if offer.status == OfferStatus.PENDING.value:
                    if _ensure_utc(offer.expires_at) > now:
                        # An active offer already exists; do not double-offer
                        return None
                    offer.status = OfferStatus.EXPIRED.value
                    offer.updated_at = now

            # Determine dispatch origin (restaurant coordinates, fallback to dropoff)
            restaurant = db.get(Actor, order.restaurant_id)
            origin_lat = (
                restaurant.lat
                if restaurant is not None and restaurant.lat is not None
                else order.dropoff_lat
            )
            origin_lng = (
                restaurant.lng
                if restaurant is not None and restaurant.lng is not None
                else order.dropoff_lng
            )
            if origin_lat is None or origin_lng is None:
                db.commit()
                return None

            nearby = location_store.find_nearby_online_riders(
                origin_lat, origin_lng, radius_km=settings.dispatch_radius_km
            )

            for rider_id, _dist_km in nearby:
                if rider_id in tried_riders:
                    continue

                rider = db.get(Actor, rider_id)
                if rider is None or not rider.is_active or rider.role != Role.RIDER.value:
                    continue

                capacity = rider.capacity if rider.capacity is not None else 2
                if _count_rider_active_orders(db, rider_id) >= capacity:
                    continue

                ttl = settings.offer_ttl_seconds
                offer = OrderOffer(
                    order_id=order.id,
                    rider_id=rider.id,
                    status=OfferStatus.PENDING.value,
                    expires_at=now + timedelta(seconds=ttl),
                )
                db.add(offer)
                db.commit()
                return offer.id, order.id, ttl

            db.commit()
            return None
        finally:
            db.close()


def _expire_offer_if_pending_sync(offer_id: str, order_id: str) -> bool:
    """Expire an unaccepted offer after timeout; returns True if order should be re-dispatched."""
    with cache.lock(f"dispatch:order:{order_id}", timeout=10.0):
        db = SessionLocal()
        try:
            offer = db.get(OrderOffer, offer_id)
            if offer is None or offer.status != OfferStatus.PENDING.value:
                return False

            now = _utcnow()
            if _ensure_utc(offer.expires_at) > now:
                return False

            offer.status = OfferStatus.EXPIRED.value
            offer.updated_at = now
            db.commit()

            order = db.get(Order, order_id)
            return (
                order is not None
                and order.status == OrderStatus.READY.value
                and order.rider_id is None
            )
        finally:
            db.close()


class DispatchWorker:
    """Background asyncio worker consuming READY order events and managing offer timeouts."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[str] | None = None
        self._worker_task: asyncio.Task | None = None
        self._timer_tasks: set[asyncio.Task] = set()
        self._running = False

    async def start(self) -> None:
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        self._running = True
        self._worker_task = asyncio.create_task(self._run_loop(), name="dispatch-worker")
        logger.info("Async dispatch worker started (backend=%s).", cache.backend)

    async def stop(self) -> None:
        self._running = False
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None

        for task in list(self._timer_tasks):
            task.cancel()
        if self._timer_tasks:
            await asyncio.gather(*self._timer_tasks, return_exceptions=True)
        self._timer_tasks.clear()
        self._queue = None
        self._loop = None
        logger.info("Async dispatch worker stopped.")

    def enqueue_order(self, order_id: str) -> None:
        """Non-blocking enqueue safe to call from sync HTTP handlers or async tasks."""
        redis_client = cache.redis_client
        if redis_client is not None:
            redis_client.rpush(REDIS_DISPATCH_QUEUE_KEY, order_id)
            return

        if self._loop is not None and self._queue is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._queue.put_nowait, order_id)

    async def _next_order_id(self) -> str | None:
        redis_client = cache.redis_client
        if redis_client is not None:
            item = await asyncio.to_thread(redis_client.blpop, REDIS_DISPATCH_QUEUE_KEY, 1)
            if item is None:
                return None
            return str(item[1])

        assert self._queue is not None
        return await self._queue.get()

    async def _run_loop(self) -> None:
        while self._running:
            try:
                order_id = await self._next_order_id()
                if not order_id:
                    continue
                created = await asyncio.to_thread(_dispatch_order_sync, order_id)
                if created is not None:
                    offer_id, oid, ttl = created
                    self._schedule_offer_timeout(offer_id, oid, ttl)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in dispatch worker loop")
                await asyncio.sleep(0.2)

    def _schedule_offer_timeout(self, offer_id: str, order_id: str, ttl_seconds: int) -> None:
        task = asyncio.create_task(
            self._watch_offer_timeout(offer_id, order_id, ttl_seconds),
            name=f"offer-timeout-{offer_id[:8]}",
        )
        self._timer_tasks.add(task)
        task.add_done_callback(self._timer_tasks.discard)

    async def _watch_offer_timeout(
        self, offer_id: str, order_id: str, ttl_seconds: int
    ) -> None:
        try:
            await asyncio.sleep(ttl_seconds)
            should_retry = await asyncio.to_thread(
                _expire_offer_if_pending_sync, offer_id, order_id
            )
            if should_retry and self._running:
                self.enqueue_order(order_id)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Error expiring offer %s", offer_id)


dispatch_worker = DispatchWorker()


def get_active_offers(db: Session, rider_id: str) -> list[OrderOffer]:
    """Return active, unexpired PENDING offers for a rider whose orders are still unassigned."""
    now = _utcnow()
    stmt = (
        select(OrderOffer)
        .join(Order, OrderOffer.order_id == Order.id)
        .where(
            OrderOffer.rider_id == rider_id,
            OrderOffer.status == OfferStatus.PENDING.value,
            Order.status == OrderStatus.READY.value,
            Order.rider_id.is_(None),
        )
        .order_by(OrderOffer.created_at.asc())
    )
    offers = db.execute(stmt).scalars().all()
    return [o for o in offers if _ensure_utc(o.expires_at) > now]


def accept_offer(db: Session, rider_id: str, offer_id: str) -> OrderOffer:
    """Atomically accept a dispatch offer, preventing double assignment and over-capacity."""
    initial = db.get(OrderOffer, offer_id)
    if initial is None:
        raise AppError(404, "OFFER_NOT_FOUND", f"Offer '{offer_id}' not found.")
    if initial.rider_id != rider_id:
        raise AppError(403, "FORBIDDEN", "This offer does not belong to the specified rider.")

    order_id = initial.order_id
    should_redispatch = False

    # Strict lock ordering: order lock -> rider lock (deadlock-free)
    with cache.lock(f"dispatch:order:{order_id}", timeout=10.0):
        with cache.lock(f"dispatch:rider:{rider_id}", timeout=10.0):
            # Re-read fresh state inside the critical section (with row locks on PostgreSQL)
            use_row_lock = _is_postgres(db)

            offer_stmt = select(OrderOffer).where(OrderOffer.id == offer_id)
            if use_row_lock:
                offer_stmt = offer_stmt.with_for_update()
            offer = db.execute(offer_stmt).scalar_one_or_none()
            if offer is None:
                raise AppError(404, "OFFER_NOT_FOUND", f"Offer '{offer_id}' not found.")

            now = _utcnow()
            if offer.status == OfferStatus.PENDING.value and _ensure_utc(offer.expires_at) <= now:
                offer.status = OfferStatus.EXPIRED.value
                offer.updated_at = now
                db.commit()
                should_redispatch = True
                # Re-enqueue outside the DB commit before raising 409
                dispatch_worker.enqueue_order(order_id)
                raise AppError(
                    409,
                    "OFFER_EXPIRED",
                    "Offer has expired after the 30-second timeout.",
                )

            if offer.status != OfferStatus.PENDING.value:
                raise AppError(
                    409,
                    "OFFER_NOT_ACTIVE",
                    f"Offer cannot be accepted in status '{offer.status}'.",
                )

            order_stmt = select(Order).where(Order.id == order_id)
            if use_row_lock:
                order_stmt = order_stmt.with_for_update()
            order = db.execute(order_stmt).scalar_one_or_none()
            if (
                order is None
                or order.status != OrderStatus.READY.value
                or order.rider_id is not None
            ):
                offer.status = OfferStatus.CANCELLED.value
                offer.updated_at = now
                db.commit()
                raise AppError(
                    409,
                    "ORDER_ALREADY_ASSIGNED",
                    "Order is no longer available for assignment.",
                )

            rider_stmt = select(Actor).where(Actor.id == rider_id)
            if use_row_lock:
                rider_stmt = rider_stmt.with_for_update()
            rider = db.execute(rider_stmt).scalar_one_or_none()
            if rider is None or not rider.is_active:
                raise AppError(404, "RIDER_NOT_FOUND", f"Rider '{rider_id}' not found.")

            capacity = rider.capacity if rider.capacity is not None else 2
            active_count = _count_rider_active_orders(db, rider_id)
            if active_count >= capacity:
                raise AppError(
                    409,
                    "RIDER_AT_CAPACITY",
                    f"Rider already has {active_count}/{capacity} active orders.",
                )

            # Atomic assignment
            order.rider_id = rider_id
            order.updated_at = now
            offer.status = OfferStatus.ACCEPTED.value
            offer.updated_at = now

            # Cancel any other pending offers for this order
            other_pending = (
                db.execute(
                    select(OrderOffer).where(
                        OrderOffer.order_id == order_id,
                        OrderOffer.id != offer_id,
                        OrderOffer.status == OfferStatus.PENDING.value,
                    )
                )
                .scalars()
                .all()
            )
            for other in other_pending:
                other.status = OfferStatus.CANCELLED.value
                other.updated_at = now

            db.commit()
            db.refresh(offer)
            db.refresh(order)

    if not should_redispatch:
        publish_order_update(db, order)
    return offer


def reject_offer(db: Session, rider_id: str, offer_id: str) -> OrderOffer:
    """Reject a pending offer and immediately re-enqueue the order for the next rider."""
    initial = db.get(OrderOffer, offer_id)
    if initial is None:
        raise AppError(404, "OFFER_NOT_FOUND", f"Offer '{offer_id}' not found.")
    if initial.rider_id != rider_id:
        raise AppError(403, "FORBIDDEN", "This offer does not belong to the specified rider.")

    order_id = initial.order_id
    with cache.lock(f"dispatch:order:{order_id}", timeout=10.0):
        offer = db.get(OrderOffer, offer_id)
        if offer is None:
            raise AppError(404, "OFFER_NOT_FOUND", f"Offer '{offer_id}' not found.")

        now = _utcnow()
        if offer.status != OfferStatus.PENDING.value:
            raise AppError(
                409,
                "OFFER_NOT_ACTIVE",
                f"Offer cannot be rejected in status '{offer.status}'.",
            )
        if _ensure_utc(offer.expires_at) <= now:
            offer.status = OfferStatus.EXPIRED.value
            offer.updated_at = now
            db.commit()
            dispatch_worker.enqueue_order(order_id)
            raise AppError(409, "OFFER_EXPIRED", "Offer has already expired.")

        offer.status = OfferStatus.REJECTED.value
        offer.updated_at = now
        db.commit()
        db.refresh(offer)

    dispatch_worker.enqueue_order(order_id)
    return offer
