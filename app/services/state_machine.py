from app.errors import AppError
from app.models import Order, OrderStatus, PaymentStatus, Role

ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.READY, OrderStatus.CANCELLED},
    OrderStatus.READY: {OrderStatus.PICKED_UP, OrderStatus.CANCELLED},
    OrderStatus.PICKED_UP: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}

TRANSITION_ROLES: dict[tuple[OrderStatus, OrderStatus], set[Role]] = {
    (OrderStatus.PLACED, OrderStatus.ACCEPTED): {Role.RESTAURANT, Role.ADMIN},
    (OrderStatus.PLACED, OrderStatus.CANCELLED): {Role.CUSTOMER, Role.RESTAURANT, Role.ADMIN},
    (OrderStatus.ACCEPTED, OrderStatus.READY): {Role.RESTAURANT, Role.ADMIN},
    (OrderStatus.ACCEPTED, OrderStatus.CANCELLED): {Role.RESTAURANT, Role.ADMIN},
    (OrderStatus.READY, OrderStatus.PICKED_UP): {Role.RIDER, Role.ADMIN},
    (OrderStatus.READY, OrderStatus.CANCELLED): {Role.ADMIN},
    (OrderStatus.PICKED_UP, OrderStatus.DELIVERED): {Role.RIDER, Role.ADMIN},
}


def validate_transition(order: Order, target: OrderStatus, actor_role: Role, actor_rider_id=None) -> None:
    allowed_targets = ALLOWED_TRANSITIONS.get(order.status, set())
    if target not in allowed_targets:
        raise AppError(
            409,
            "INVALID_STATE_TRANSITION",
            f"Cannot transition order from {order.status.value} to {target.value}",
        )

    allowed_roles = TRANSITION_ROLES.get((order.status, target), set())
    if actor_role not in allowed_roles:
        raise AppError(403, "FORBIDDEN", "Role cannot perform this state transition")

    if target == OrderStatus.ACCEPTED and order.payment_status != PaymentStatus.SUCCEEDED:
        raise AppError(
            409,
            "PAYMENT_REQUIRED",
            "Order cannot be accepted before payment.succeeded webhook is processed",
        )

    if target in {OrderStatus.PICKED_UP, OrderStatus.DELIVERED} and actor_role == Role.RIDER:
        if order.assigned_rider_id != actor_rider_id:
            raise AppError(403, "NOT_ASSIGNED_RIDER", "Only the assigned rider can update this order")