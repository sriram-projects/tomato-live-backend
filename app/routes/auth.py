"""M1 Authentication & actor profile routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import (
    create_access_token,
    get_current_actor,
    hash_password,
    verify_password,
)
from app.database import get_db
from app.errors import AppError
from app.models import Actor, Role
from app.schemas import ActorOut, AuthResponse, LoginRequest, RegisterRequest

router = APIRouter(prefix="/api/auth", tags=["Auth"])


@router.post(
    "/register",
    response_model=AuthResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new actor (customer, restaurant, rider, or admin)",
)
def register(payload: RegisterRequest, db: Session = Depends(get_db)) -> AuthResponse:
    email_norm = payload.email.strip().lower()
    existing = db.execute(select(Actor).where(Actor.email == email_norm)).scalar_one_or_none()
    if existing is not None:
        raise AppError(409, "EMAIL_ALREADY_EXISTS", f"Email '{email_norm}' is already registered.")

    capacity = payload.capacity
    if payload.role == Role.RIDER and capacity is None:
        capacity = 2

    actor = Actor(
        email=email_norm,
        name=payload.name.strip(),
        password_hash=hash_password(payload.password),
        role=payload.role.value,
        lat=payload.lat,
        lng=payload.lng,
        capacity=capacity,
    )
    db.add(actor)
    db.commit()
    db.refresh(actor)

    token = create_access_token(actor.id, actor.role)
    return AuthResponse(token=token, actor=ActorOut.model_validate(actor))


@router.post(
    "/login",
    response_model=AuthResponse,
    summary="Authenticate with email and password to obtain a JWT",
)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> AuthResponse:
    email_norm = payload.email.strip().lower()
    actor = db.execute(select(Actor).where(Actor.email == email_norm)).scalar_one_or_none()
    if actor is None or not verify_password(payload.password, actor.password_hash):
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password.")
    if not actor.is_active:
        raise AppError(403, "ACCOUNT_INACTIVE", "This account is inactive.")

    token = create_access_token(actor.id, actor.role)
    return AuthResponse(token=token, actor=ActorOut.model_validate(actor))


@router.get(
    "/me",
    response_model=ActorOut,
    summary="Return the currently authenticated actor",
)
def me(actor: Actor = Depends(get_current_actor)) -> ActorOut:
    return ActorOut.model_validate(actor)
