"""M7 AI Support service with real DB/location tool calling and deterministic fallback."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Actor, OfferStatus, Order, OrderOffer, OrderStatus
from app.schemas import GeoPoint, SupportAskResponse
from app.services.location_service import location_store
from app.services.tracking_service import calculate_eta_minutes

logger = logging.getLogger(__name__)

PREP_DELAY_MINUTES = 10.0
PICKUP_DELAY_MINUTES = 15.0
TRAFFIC_ETA_THRESHOLD_MINUTES = 20.0


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_order_diagnostics(db: Session, order: Order) -> dict:
    """Grounded tool function reading real DB order state, offers, and live rider location."""
    now = datetime.now(timezone.utc)
    status = OrderStatus(order.status)

    # Time spent in current status
    status_since = _ensure_utc(order.updated_at or order.created_at)
    minutes_in_status = round(max(0.0, (now - status_since).total_seconds() / 60.0), 1)

    # Inspect dispatch offers for rider-availability diagnosis
    offers = (
        db.execute(select(OrderOffer).where(OrderOffer.order_id == order.id))
        .scalars()
        .all()
    )
    expired_or_rejected = sum(
        1
        for o in offers
        if o.status in {OfferStatus.EXPIRED.value, OfferStatus.REJECTED.value}
    )
    pending_offers = sum(
        1
        for o in offers
        if o.status == OfferStatus.PENDING.value and _ensure_utc(o.expires_at) > now
    )

    # Live rider location & liveness
    rider_coords: tuple[float, float] | None = None
    rider_location: dict[str, float] | None = None
    rider_online: bool | None = None
    rider_last_seen_seconds_ago: float | None = None

    if order.rider_id:
        loc = location_store.get_rider_location(order.rider_id, require_online=False)
        if loc is not None:
            r_lat, r_lng, last_seen_ts = loc
            rider_coords = (r_lat, r_lng)
            rider_location = {"lat": r_lat, "lng": r_lng}
            age = max(0.0, time.time() - last_seen_ts)
            rider_last_seen_seconds_ago = round(age, 1)
            rider_online = age <= settings.rider_offline_seconds
        else:
            rider = db.get(Actor, order.rider_id)
            if rider is not None and rider.lat is not None and rider.lng is not None:
                rider_coords = (rider.lat, rider.lng)
                rider_location = {"lat": rider.lat, "lng": rider.lng}
                rider_online = False

    restaurant = db.get(Actor, order.restaurant_id)
    eta_minutes = calculate_eta_minutes(order, restaurant, rider_coords)

    # Classify delay_reason strictly from real observed state
    delay_reason = "NONE"
    if status == OrderStatus.CANCELLED:
        delay_reason = "ORDER_CANCELLED"
    elif status == OrderStatus.DELIVERED:
        delay_reason = "NONE"
    elif status == OrderStatus.READY and order.rider_id is None:
        delay_reason = "RIDER_UNAVAILABLE"
    elif status in {OrderStatus.PLACED, OrderStatus.ACCEPTED}:
        if minutes_in_status >= PREP_DELAY_MINUTES:
            delay_reason = "RESTAURANT_PREP_DELAY"
    elif status == OrderStatus.PICKED_UP:
        if (
            (eta_minutes is not None and eta_minutes >= TRAFFIC_ETA_THRESHOLD_MINUTES)
            or minutes_in_status >= PICKUP_DELAY_MINUTES
            or rider_online is False
        ):
            delay_reason = "TRAFFIC_DELAY"

    return {
        "order_id": order.id,
        "status": status.value,
        "payment_status": order.payment_status,
        "minutes_in_current_status": minutes_in_status,
        "rider_id": order.rider_id,
        "rider_location": rider_location,
        "rider_online": rider_online,
        "rider_last_seen_seconds_ago": rider_last_seen_seconds_ago,
        "eta_minutes": eta_minutes,
        "pending_offers": pending_offers,
        "expired_or_rejected_offers": expired_or_rejected,
        "delay_reason": delay_reason,
    }


def _deterministic_answer(question: str, diag: dict) -> str:
    """Grounded deterministic response using only facts returned by get_order_diagnostics."""
    status = diag["status"]
    delay_reason = diag["delay_reason"]
    eta = diag["eta_minutes"]
    loc = diag["rider_location"]
    mins = diag["minutes_in_current_status"]

    status_phrases = {
        "PLACED": f"Your order is currently PLACED (waiting for payment/restaurant acceptance for {mins} min).",
        "ACCEPTED": f"Your order is ACCEPTED and being prepared by the restaurant ({mins} min in prep).",
        "READY": (
            "Your order is READY at the restaurant and assigned to a rider heading for pickup."
            if diag["rider_id"]
            else "Your order is READY at the restaurant and waiting for a nearby available rider to accept dispatch."
        ),
        "PICKED_UP": "Your order has been PICKED_UP and is on the way to your dropoff location.",
        "DELIVERED": "Your order has already been DELIVERED.",
        "CANCELLED": "Your order has been CANCELLED.",
    }
    parts = [status_phrases.get(status, f"Your order status is {status}.")]

    if loc is not None:
        parts.append(f"Last known rider location: ({loc['lat']}, {loc['lng']}).")
    if eta is not None and status not in {"DELIVERED", "CANCELLED"}:
        parts.append(f"Estimated time of arrival: ~{eta} minutes.")

    delay_explanations = {
        "RIDER_UNAVAILABLE": (
            f"Delay reason: RIDER_UNAVAILABLE (no rider assigned yet; "
            f"{diag['pending_offers']} pending offer(s), {diag['expired_or_rejected_offers']} expired/rejected)."
        ),
        "RESTAURANT_PREP_DELAY": (
            f"Delay reason: RESTAURANT_PREP_DELAY (order has been in {status} for {mins} minutes)."
        ),
        "TRAFFIC_DELAY": (
            "Delay reason: TRAFFIC_DELAY (delivery transit is taking longer than usual or rider GPS is delayed)."
        ),
        "ORDER_CANCELLED": "Delay reason: ORDER_CANCELLED.",
        "NONE": "No significant delay detected at this stage.",
    }
    if "late" in question.lower() or "delay" in question.lower() or delay_reason != "NONE":
        parts.append(delay_explanations.get(delay_reason, f"Delay reason: {delay_reason}."))

    return " ".join(parts)


def _call_openai_with_tools(
    question: str,
    diag: dict,
) -> str | None:
    """Invoke OpenAI Chat Completions with function calling backed by get_order_diagnostics."""
    api_key = os.getenv("OPENAI_API_KEY", settings.openai_api_key).strip()
    if not api_key:
        return None

    model = os.getenv("OPENAI_MODEL", settings.openai_model).strip() or "gpt-4o-mini"
    endpoint = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_order_diagnostics",
                "description": (
                    "Fetch live database order status, rider GPS coordinates, ETA in minutes, "
                    "offer counts, and classified delay_reason for the order."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                    },
                    "required": ["order_id"],
                },
            },
        }
    ]

    messages: list[dict] = [
        {
            "role": "system",
            "content": (
                "You are Tomato Live Support. Always call get_order_diagnostics before answering. "
                "Report ONLY facts returned by the tool. Never invent a status, ETA, or location. "
                "Keep your answer concise (2-3 sentences) and mention the exact status and delay_reason."
            ),
        },
        {
            "role": "user",
            "content": f"Order ID: {diag['order_id']}\nQuestion: {question}",
        },
    ]

    def _post(body: dict) -> dict:
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        first = _post(
            {
                "model": model,
                "messages": messages,
                "tools": tools,
                "tool_choice": {"type": "function", "function": {"name": "get_order_diagnostics"}},
                "temperature": 0.1,
            }
        )
        msg = first["choices"][0]["message"]
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            return msg.get("content")

        messages.append(msg)
        for tc in tool_calls:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": json.dumps(diag),
                }
            )

        second = _post(
            {
                "model": model,
                "messages": messages,
                "temperature": 0.1,
            }
        )
        content = second["choices"][0]["message"].get("content")
        return content.strip() if content else None
    except (urllib.error.URLError, KeyError, IndexError, TimeoutError, json.JSONDecodeError) as exc:
        logger.warning("LLM support call failed (%s); using deterministic fallback.", exc)
        return None


def answer_support_question(
    db: Session,
    order: Order,
    question: str,
) -> SupportAskResponse:
    """Answer a support question grounded in live DB order state and rider location."""
    diag = get_order_diagnostics(db, order)

    llm_answer = _call_openai_with_tools(question, diag)
    if llm_answer:
        answer = llm_answer
        source = "llm"
    else:
        answer = _deterministic_answer(question, diag)
        source = "deterministic_fallback"

    loc = diag["rider_location"]
    rider_loc_model = GeoPoint(lat=loc["lat"], lng=loc["lng"]) if loc is not None else None

    return SupportAskResponse(
        order_id=order.id,
        status=OrderStatus(diag["status"]),
        delay_reason=diag["delay_reason"],
        eta_minutes=diag["eta_minutes"],
        rider_location=rider_loc_model,
        answer=answer,
        source=source,
        tool_data=diag,
    )
