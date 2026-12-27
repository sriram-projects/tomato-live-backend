"""Strict M2 Order State Machine with role-based transition rules."""

from __future__ import annotations

from app.errors import AppError
from app.models import OrderStatus, Role

# Strict legal transition graph:
#   PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED
#   CANCELLED is only legal before pickup (PLACED, ACCEPTED, READY).
#   DELIVERED and CANCELLED are terminal states.
ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PLACED: frozenset({OrderStatus.ACCEPTED, OrderStatus.CANCELLED}),
    OrderStatus.ACCEPTED: frozenset({OrderStatus.READY, OrderStatus.CANCELLED}),
    OrderStatus.READY: frozenset({OrderStatus.PICKED_UP, OrderStatus.CANCELLED}),
    OrderStatus.PICKED_UP: frozenset({OrderStatus.DELIVERED}),
    OrderStatus.DELIVERED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
}

# Which roles may trigger each legal transition.
TRANSITION_ROLES: dict[tuple[OrderStatus, OrderStatus], frozenset[Role]] = {
    (OrderStatus.PLACED, OrderStatus.ACCEPTED): frozenset({Role.RESTAURANT, Role.ADMIN}),
    (OrderStatus.ACCEPTED, OrderStatus.READY): frozenset({Role.RESTAURANT, Role.ADMIN}),
    (OrderStatus.READY, OrderStatus.PICKED_UP): frozenset({Role.RIDER, Role.ADMIN}),
    (OrderStatus.PICKED_UP, OrderStatus.DELIVERED): frozenset({Role.RIDER, Role.ADMIN}),
    # Customer can cancel while PLACED; restaurant/admin can cancel up until READY.
    (OrderStatus.PLACED, OrderStatus.CANCELLED): frozenset(
        {Role.CUSTOMER, Role.RESTAURANT, Role.ADMIN}
    ),
    (OrderStatus.ACCEPTED, OrderStatus.CANCELLED): frozenset({Role.RESTAURANT, Role.ADMIN}),
    (OrderStatus.READY, OrderStatus.CANCELLED): frozenset({Role.RESTAURANT, Role.ADMIN}),
}


def validate_transition(
    current: OrderStatus,
    target: OrderStatus,
    actor_role: Role,
) -> None:
    """Validate transition legality (409 Conflict) and role permission (403 Forbidden)."""
    allowed_targets = ALLOWED_TRANSITIONS.get(current, frozenset())
    if target not in allowed_targets:
        raise AppError(
            409,
            "ILLEGAL_STATE_TRANSITION",
            f"Cannot transition order from '{current.value}' to '{target.value}'.",
        )

    allowed_roles = TRANSITION_ROLES.get((current, target), frozenset())
    if actor_role not in allowed_roles:
        raise AppError(
            403,
            "FORBIDDEN",
            f"Role '{actor_role.value}' cannot transition order from "
            f"'{current.value}' to '{target.value}'.",
        )
