"""Pydantic v2 request and response schemas."""

from __future__ import annotations

from datetime import datetime

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from app.models import OrderStatus, Role


# ---------------------------------------------------------------------------
# Error Envelope
# ---------------------------------------------------------------------------


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorEnvelope(BaseModel):
    error: ErrorDetail


# ---------------------------------------------------------------------------
# Auth & Actors (M1)
# ---------------------------------------------------------------------------


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    name: str = Field(..., min_length=1, max_length=120)
    role: Role = Role.CUSTOMER
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    capacity: int | None = Field(default=None, ge=1, le=20)


class LoginRequest(BaseModel):
    email: str
    password: str


class ActorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    email: str
    name: str
    role: Role
    lat: float | None = None
    lng: float | None = None
    capacity: int | None = None
    created_at: datetime


class AuthResponse(BaseModel):
    token: str
    token_type: str = "bearer"
    actor: ActorOut


# ---------------------------------------------------------------------------
# Orders & State Machine (M2)
# ---------------------------------------------------------------------------


class OrderItemIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    quantity: int = Field(default=1, ge=1, le=100)
    unit_price: float = Field(
        ...,
        ge=0,
        validation_alias=AliasChoices("unit_price", "price"),
    )


class OrderCreateRequest(BaseModel):
    restaurant_id: str = Field(..., min_length=1)
    items: list[OrderItemIn] = Field(default_factory=list)
    total: float | None = Field(default=None, gt=0)
    dropoff_lat: float | None = Field(default=None, ge=-90, le=90)
    dropoff_lng: float | None = Field(default=None, ge=-180, le=180)
    notes: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_items_or_total(self) -> "OrderCreateRequest":
        if not self.items and self.total is None:
            raise ValueError("Provide at least one item or a positive total.")
        return self


class OrderStatusUpdateRequest(BaseModel):
    status: OrderStatus
    reason: str | None = Field(default=None, max_length=255)


class OrderStatusEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    from_status: OrderStatus | None = None
    to_status: OrderStatus
    actor_id: str | None = None
    reason: str | None = None
    created_at: datetime


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    status: OrderStatus
    total: float
    customer_id: str
    restaurant_id: str
    rider_id: str | None = None
    items: list[dict]
    dropoff_lat: float | None = None
    dropoff_lng: float | None = None
    notes: str | None = None
    idempotency_key: str
    created_at: datetime
    updated_at: datetime
    events: list[OrderStatusEventOut] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Eval Test Hook
# ---------------------------------------------------------------------------


class GeoPoint(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=100)
    restaurants: int = Field(default=0, ge=0, le=100)
    customers: int = Field(default=0, ge=0, le=100)
    near: GeoPoint = Field(default_factory=lambda: GeoPoint(lat=12.9716, lng=77.5946))
    rider_capacity: int = Field(default=2, ge=1, le=20)


class EvalRiderOut(BaseModel):
    id: str
    token: str
    capacity: int


class EvalActorTokenOut(BaseModel):
    id: str
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[EvalRiderOut]
    restaurants: list[EvalActorTokenOut]
    customers: list[EvalActorTokenOut]


# ---------------------------------------------------------------------------
# Rider Location (M3) & Dispatch Offers (M4)
# ---------------------------------------------------------------------------


class LocationUpdateRequest(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class LocationUpdateResponse(BaseModel):
    rider_id: str
    lat: float
    lng: float
    last_seen: datetime


class OfferItemOut(BaseModel):
    offer_id: str
    order_id: str
    expires_at: datetime


class RiderOffersResponse(BaseModel):
    offers: list[OfferItemOut]


class OfferActionResponse(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    status: str


# ---------------------------------------------------------------------------
# Live Tracking SSE (M5)
# ---------------------------------------------------------------------------


class TrackingEventOut(BaseModel):
    order_id: str
    status: OrderStatus
    rider_id: str | None = None
    rider_location: GeoPoint | None = None
    eta_minutes: float | None = None
    timestamp: datetime


# ---------------------------------------------------------------------------
# Payment Webhook (M6)
# ---------------------------------------------------------------------------


class PaymentWebhookData(BaseModel):
    order_id: str = Field(..., min_length=1)
    amount: float = Field(..., ge=0)


class PaymentWebhookRequest(BaseModel):
    id: str = Field(..., min_length=1, max_length=128)
    type: str = Field(..., min_length=1, max_length=64)
    data: PaymentWebhookData


class PaymentWebhookResponse(BaseModel):
    received: bool = True
    event_id: str
    order_id: str
    order_status: OrderStatus
    payment_status: str


# ---------------------------------------------------------------------------
# AI Support (M7)
# ---------------------------------------------------------------------------


class SupportAskRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    question: str = Field(..., min_length=1, max_length=500)


class SupportAskResponse(BaseModel):
    order_id: str
    status: OrderStatus
    delay_reason: str
    eta_minutes: float | None = None
    rider_location: GeoPoint | None = None
    answer: str
    source: str
    tool_data: dict
