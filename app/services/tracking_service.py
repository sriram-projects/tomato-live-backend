"""M5 Live Tracking SSE hub and dynamic ETA calculator."""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Actor, Order, OrderStatus
from app.services.location_service import haversine_km, location_store


def calculate_eta_minutes(
    order: Order,
    restaurant: Actor | None,
    rider_coords: tuple[float, float] | None,
) -> float | None:
    """Calculate dynamic ETA in minutes from distance / avg rider speed."""
    status = OrderStatus(order.status)
    if status == OrderStatus.DELIVERED:
        return 0.0
    if status == OrderStatus.CANCELLED or rider_coords is None:
        return None

    r_lat, r_lng = rider_coords
    has_dropoff = order.dropoff_lat is not None and order.dropoff_lng is not None
    has_restaurant = (
        restaurant is not None
        and restaurant.lat is not None
        and restaurant.lng is not None
    )

    distance_km: float | None = None
    if status == OrderStatus.PICKED_UP:
        if has_dropoff:
            distance_km = haversine_km(r_lat, r_lng, order.dropoff_lat, order.dropoff_lng)
    else:
        # Before pickup: rider -> restaurant -> dropoff (when both are known)
        if has_restaurant and has_dropoff:
            distance_km = haversine_km(r_lat, r_lng, restaurant.lat, restaurant.lng) + haversine_km(
                restaurant.lat, restaurant.lng, order.dropoff_lat, order.dropoff_lng
            )
        elif has_dropoff:
            distance_km = haversine_km(r_lat, r_lng, order.dropoff_lat, order.dropoff_lng)
        elif has_restaurant:
            distance_km = haversine_km(r_lat, r_lng, restaurant.lat, restaurant.lng)

    if distance_km is None:
        return None

    speed_kmh = max(settings.avg_rider_speed_kmh, 1.0)
    eta = (distance_km / speed_kmh) * 60.0
    return round(eta, 1)


def build_tracking_payload(db: Session, order: Order) -> dict:
    """Build a JSON-serializable tracking snapshot for an order."""
    rider_location: dict[str, float] | None = None
    rider_coords: tuple[float, float] | None = None

    if order.rider_id:
        loc = location_store.get_rider_location(order.rider_id, require_online=False)
        if loc is not None:
            rider_coords = (loc[0], loc[1])
            rider_location = {"lat": loc[0], "lng": loc[1]}
        else:
            rider = db.get(Actor, order.rider_id)
            if rider is not None and rider.lat is not None and rider.lng is not None:
                rider_coords = (rider.lat, rider.lng)
                rider_location = {"lat": rider.lat, "lng": rider.lng}

    restaurant = db.get(Actor, order.restaurant_id)
    eta = calculate_eta_minutes(order, restaurant, rider_coords)

    return {
        "order_id": order.id,
        "status": order.status,
        "rider_id": order.rider_id,
        "rider_location": rider_location,
        "eta_minutes": eta,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


class TrackingHub:
    """Thread-safe in-process pub/sub fanout for per-order SSE streams."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[
            str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict]]]
        ] = {}

    def subscribe(self, order_id: str) -> asyncio.Queue[dict]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=100)
        with self._lock:
            self._subscribers.setdefault(order_id, set()).add((loop, queue))
        return queue

    def unsubscribe(self, order_id: str, queue: asyncio.Queue[dict]) -> None:
        with self._lock:
            subs = self._subscribers.get(order_id)
            if not subs:
                return
            to_remove = [item for item in subs if item[1] is queue]
            for item in to_remove:
                subs.discard(item)
            if not subs:
                self._subscribers.pop(order_id, None)

    def publish(self, order_id: str, payload: dict) -> None:
        with self._lock:
            subs = list(self._subscribers.get(order_id, ()))

        for loop, queue in subs:
            if loop.is_closed():
                continue

            def _push(q: asyncio.Queue[dict] = queue, data: dict = payload) -> None:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(data)
                except asyncio.QueueFull:
                    pass

            try:
                loop.call_soon_threadsafe(_push)
            except RuntimeError:
                pass


tracking_hub = TrackingHub()


def publish_order_update(db: Session, order: Order) -> None:
    """Broadcast an updated tracking snapshot to all SSE subscribers of an order."""
    payload = build_tracking_payload(db, order)
    tracking_hub.publish(order.id, payload)


def publish_rider_location_updates(db: Session, rider_id: str) -> None:
    """Broadcast updated rider coordinates & ETA to all active orders for this rider."""
    stmt = select(Order).where(
        Order.rider_id == rider_id,
        Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
    )
    active_orders = db.execute(stmt).scalars().all()
    for order in active_orders:
        publish_order_update(db, order)
