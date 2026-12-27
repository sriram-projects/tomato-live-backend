"""M3 Rider location updates & M4 dispatch offer routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth import require_roles
from app.database import get_db
from app.errors import AppError
from app.models import Actor, Role
from app.schemas import (
    LocationUpdateRequest,
    LocationUpdateResponse,
    OfferActionResponse,
    OfferItemOut,
    RiderOffersResponse,
)
from app.services import dispatch_service
from app.services.location_service import location_store
from app.services.tracking_service import publish_rider_location_updates

router = APIRouter(prefix="/api/riders", tags=["Riders & Dispatch"])


def _authorize_rider_access(actor: Actor, rider_id: str, db: Session) -> Actor:
    """Allow a rider to act only on their own ID, or an admin on any valid rider."""
    if actor.role != Role.ADMIN.value and actor.id != rider_id:
        raise AppError(403, "FORBIDDEN", "You can only access your own rider resources.")
    rider = db.get(Actor, rider_id)
    if rider is None or rider.role != Role.RIDER.value:
        raise AppError(404, "RIDER_NOT_FOUND", f"Rider '{rider_id}' not found.")
    return rider


@router.post(
    "/{rider_id}/location",
    response_model=LocationUpdateResponse,
    summary="Update a rider's live GPS location and last_seen heartbeat",
)
def update_rider_location(
    rider_id: str,
    payload: LocationUpdateRequest,
    actor: Actor = Depends(require_roles(Role.RIDER, Role.ADMIN)),
    db: Session = Depends(get_db),
) -> LocationUpdateResponse:
    rider = _authorize_rider_access(actor, rider_id, db)

    last_seen = location_store.update_rider_location(rider.id, payload.lat, payload.lng)
    rider.lat = payload.lat
    rider.lng = payload.lng
    db.commit()

    # Push live coordinates & recalculated ETA to any SSE tracking streams
    publish_rider_location_updates(db, rider.id)

    return LocationUpdateResponse(
        rider_id=rider.id,
        lat=payload.lat,
        lng=payload.lng,
        last_seen=last_seen,
    )


@router.get(
    "/{rider_id}/offers",
    response_model=RiderOffersResponse,
    summary="List active unexpired dispatch offers for a rider",
)
def list_rider_offers(
    rider_id: str,
    actor: Actor = Depends(require_roles(Role.RIDER, Role.ADMIN)),
    db: Session = Depends(get_db),
) -> RiderOffersResponse:
    rider = _authorize_rider_access(actor, rider_id, db)
    offers = dispatch_service.get_active_offers(db, rider.id)
    return RiderOffersResponse(
        offers=[
            OfferItemOut(
                offer_id=o.id,
                order_id=o.order_id,
                expires_at=o.expires_at,
            )
            for o in offers
        ]
    )


@router.post(
    "/{rider_id}/offers/{offer_id}/accept",
    response_model=OfferActionResponse,
    summary="Atomically accept a dispatch offer before its 30-second timeout",
)
def accept_rider_offer(
    rider_id: str,
    offer_id: str,
    actor: Actor = Depends(require_roles(Role.RIDER, Role.ADMIN)),
    db: Session = Depends(get_db),
) -> OfferActionResponse:
    rider = _authorize_rider_access(actor, rider_id, db)
    offer = dispatch_service.accept_offer(db, rider.id, offer_id)
    return OfferActionResponse(
        offer_id=offer.id,
        order_id=offer.order_id,
        rider_id=offer.rider_id,
        status=offer.status,
    )


@router.post(
    "/{rider_id}/offers/{offer_id}/reject",
    response_model=OfferActionResponse,
    summary="Reject a pending dispatch offer and trigger dispatch to the next rider",
)
def reject_rider_offer(
    rider_id: str,
    offer_id: str,
    actor: Actor = Depends(require_roles(Role.RIDER, Role.ADMIN)),
    db: Session = Depends(get_db),
) -> OfferActionResponse:
    rider = _authorize_rider_access(actor, rider_id, db)
    offer = dispatch_service.reject_offer(db, rider.id, offer_id)
    return OfferActionResponse(
        offer_id=offer.id,
        order_id=offer.order_id,
        rider_id=offer.rider_id,
        status=offer.status,
    )
