"""Evaluation / test-hook service for provisioning actors near a coordinate."""

from __future__ import annotations

import json
import random
import uuid

from sqlalchemy.orm import Session

from app.auth import create_access_token, hash_password
from app.cache import cache
from app.models import Actor, Role
from app.schemas import (
    EvalActorsRequest,
    EvalActorsResponse,
    EvalActorTokenOut,
    EvalRiderOut,
)
from app.services.location_service import location_store

# Pre-computed password hash for eval actors (avoids slow scrypt in bulk creation)
_EVAL_PASSWORD_HASH = hash_password("eval-password-123")


def _jitter_coord(lat: float, lng: float) -> tuple[float, float]:
    """Return a coordinate within ~50-500m of (lat, lng)."""
    dlat = random.uniform(-0.004, 0.004)
    dlng = random.uniform(-0.004, 0.004)
    return round(max(-90.0, min(90.0, lat + dlat)), 6), round(
        max(-180.0, min(180.0, lng + dlng)), 6
    )


def provision_eval_actors(
    db: Session, payload: EvalActorsRequest
) -> EvalActorsResponse:
    """Create requested riders, restaurants, and customers and return their JWTs."""
    riders_out: list[EvalRiderOut] = []
    restaurants_out: list[EvalActorTokenOut] = []
    customers_out: list[EvalActorTokenOut] = []

    base_lat = payload.near.lat
    base_lng = payload.near.lng

    def _make_actor(role: Role, index: int, capacity: int | None = None) -> Actor:
        lat, lng = _jitter_coord(base_lat, base_lng)
        short_id = uuid.uuid4().hex[:8]
        actor = Actor(
            email=f"eval-{role.value}-{index}-{short_id}@tomato.local",
            name=f"Eval {role.value.title()} {index + 1}",
            password_hash=_EVAL_PASSWORD_HASH,
            role=role.value,
            lat=lat,
            lng=lng,
            capacity=capacity,
        )
        db.add(actor)
        return actor

    rider_models = [
        _make_actor(Role.RIDER, i, capacity=payload.rider_capacity)
        for i in range(payload.riders)
    ]
    restaurant_models = [
        _make_actor(Role.RESTAURANT, i) for i in range(payload.restaurants)
    ]
    customer_models = [
        _make_actor(Role.CUSTOMER, i) for i in range(payload.customers)
    ]

    db.commit()

    for rider in rider_models:
        token = create_access_token(rider.id, Role.RIDER)
        # Seed rider location into M3 location store so eval riders start online
        if rider.lat is not None and rider.lng is not None:
            location_store.update_rider_location(rider.id, rider.lat, rider.lng)
        # Seed rider location & capacity into cache for downstream dispatch phases
        cache.set(
            f"rider:state:{rider.id}",
            json.dumps(
                {
                    "lat": rider.lat,
                    "lng": rider.lng,
                    "capacity": rider.capacity,
                    "active_orders": 0,
                }
            ),
        )
        riders_out.append(
            EvalRiderOut(
                id=rider.id,
                token=token,
                capacity=rider.capacity or payload.rider_capacity,
            )
        )

    for restaurant in restaurant_models:
        restaurants_out.append(
            EvalActorTokenOut(
                id=restaurant.id,
                token=create_access_token(restaurant.id, Role.RESTAURANT),
            )
        )

    for customer in customer_models:
        customers_out.append(
            EvalActorTokenOut(
                id=customer.id,
                token=create_access_token(customer.id, Role.CUSTOMER),
            )
        )

    return EvalActorsResponse(
        riders=riders_out,
        restaurants=restaurants_out,
        customers=customers_out,
    )
