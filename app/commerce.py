"""Cart, preview, order and cancel. Every function takes the user, and only touches that user's rows."""
import hashlib
import secrets
import time
from datetime import datetime, timezone

from sqlalchemy import delete, select, update

from . import catalog
from .config import (CONFIRMATION_TTL_SECONDS, HIGH_VALUE_LIMIT, MAX_QUANTITY, SIM_ACCEPT_AFTER,
                     SIM_PREPARE_AFTER, SIM_SECONDS_PER_MINUTE)
from .db import CartItem, Confirmation, Order, Session, User
from .errors import TwiggyError
from .rules import why_blocked
from .schemas import Cart, CartLine, HistoryEntry, OrderOut, Preview

LIFECYCLE = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
CANCELLABLE = ("PLACED", "ACCEPTED")


# --- Cart -------------------------------------------------------------------------------------------

def _lines(db, user: User) -> list[CartItem]:
    return list(db.scalars(select(CartItem).where(CartItem.user_id == user.id).order_by(CartItem.added_at)))


def _cart_out(user: User, items: list[CartItem]) -> Cart:
    lines = []
    for item in items:
        d = catalog.DISHES[item.dish_id]
        lines.append(CartLine(dish_id=d.id, name=d.name, quantity=item.quantity, unit_price=d.price,
                              line_total=d.price * item.quantity, spice_level=d.spice_level,
                              veg_type=d.veg_type, allergens=d.allergens))
    if not lines:
        return Cart(restaurant_id=None, restaurant_name=None, items=[], total=0, eta_minutes=None,
                    default_budget=user.budget, over_budget=False, warnings=[])
    r = catalog.RESTAURANTS[catalog.DISHES[lines[0].dish_id].restaurant_id]
    total = sum(line.line_total for line in lines)
    slowest = max(catalog.DISHES[line.dish_id].prep_minutes for line in lines)
    over = user.budget is not None and total > user.budget
    warnings = []
    if over:
        warnings.append(f"OVER BUDGET: total ₹{total} is above the user's default budget of ₹{user.budget}")
    if total > HIGH_VALUE_LIMIT:
        warnings.append(f"HIGH VALUE: total ₹{total} is above ₹{HIGH_VALUE_LIMIT}, so the user is asked twice")
    return Cart(restaurant_id=r.id, restaurant_name=r.name, items=lines, total=total,
                eta_minutes=slowest + catalog.travel(user, r)[1], default_budget=user.budget,
                over_budget=over, warnings=warnings)


def view_cart(user: User) -> Cart:
    with Session() as db:
        return _cart_out(user, _lines(db, user))


def check_orderable(user: User, dish, diet: str | None = None, avoid: tuple[str, ...] = ()) -> None:
    """The guardrail. Raises if this user must not receive this dish."""
    blocked = why_blocked(dish, catalog.diets_for(user, diet), [*user.allergens, *avoid])
    if blocked:
        raise TwiggyError(blocked[0], blocked[1] + ". It was not added.", 422)
    r = catalog.RESTAURANTS[dish.restaurant_id]
    if not r.is_open:
        raise TwiggyError("RESTAURANT_CLOSED", f"{r.name} is closed and cannot take orders", 409)
    if r.city != user.city:
        raise TwiggyError("OUT_OF_AREA", f"{r.name} is in {r.city} and does not deliver to {user.city}", 409)


def add_to_cart(user: User, dish_id: str, quantity: int = 1, mode: str = "add", replace_cart: bool = False,
                max_total: int | None = None, diet: str | None = None, avoid: tuple[str, ...] = ()) -> Cart:
    """mode='add' adds to what is there; mode='set' makes the quantity exactly this (0 removes the dish)."""
    dish = catalog.get_dish(dish_id)
    if not (0 if mode == "set" else 1) <= quantity <= MAX_QUANTITY:
        raise TwiggyError("BAD_QUANTITY", f"Quantity must be between 1 and {MAX_QUANTITY}", 422)
    if quantity > 0:
        check_orderable(user, dish, diet, avoid)

    with Session.begin() as db:  # any error below rolls the whole change back
        lines = _lines(db, user)
        other = next((i for i in lines if catalog.DISHES[i.dish_id].restaurant_id != dish.restaurant_id), None)
        if other and quantity > 0:
            if not replace_cart:
                name = catalog.RESTAURANTS[catalog.DISHES[other.dish_id].restaurant_id].name
                raise TwiggyError("DIFFERENT_RESTAURANT",
                                  f"The cart has dishes from {name}, and one order can only come from one restaurant. "
                                  "Set replace_cart=true to start a new cart", 409)
            db.execute(delete(CartItem).where(CartItem.user_id == user.id))
            db.expire_all()

        item = db.get(CartItem, (user.id, dish.id))
        new_quantity = quantity + (item.quantity if item and mode == "add" else 0)
        if new_quantity > MAX_QUANTITY:
            raise TwiggyError("BAD_QUANTITY", f"At most {MAX_QUANTITY} of one dish per order", 422)
        if new_quantity == 0:
            if item:
                db.delete(item)
        elif item:
            item.quantity = new_quantity
        else:
            db.add(CartItem(user_id=user.id, dish_id=dish.id, quantity=new_quantity, added_at=time.time()))
        db.flush()
        cart = _cart_out(user, _lines(db, user))
        if max_total is not None and quantity > 0 and cart.total > max_total:
            raise TwiggyError("OVER_LIMIT", f"That would make the total ₹{cart.total}, above the ₹{max_total} "
                              "limit for this request. The cart was not changed", 422)
        return cart


def clear_cart(user: User) -> Cart:
    with Session.begin() as db:
        db.execute(delete(CartItem).where(CartItem.user_id == user.id))
    return view_cart(user)


# --- Preview and place ------------------------------------------------------------------------------

def _cart_hash(user: User, cart: Cart) -> str:
    """Fingerprint of what the user saw. If anything in it changes, the confirmation is void."""
    seen = [(line.dish_id, line.quantity, line.unit_price) for line in cart.items]
    return hashlib.sha256(repr((sorted(seen), user.address, user.lat, user.lng)).encode()).hexdigest()


def _new_confirmation(db, user: User, cart: Cart, stage: int) -> str:
    cid = "cnf_" + secrets.token_urlsafe(18)
    db.add(Confirmation(id=cid, user_id=user.id, cart_hash=_cart_hash(user, cart), stage=stage,
                        expires_at=time.time() + CONFIRMATION_TTL_SECONDS))
    return cid


def _checked_cart(db, user: User) -> Cart:
    """Re-run every guardrail: the profile or the restaurant may have changed since the dish was added."""
    items = _lines(db, user)
    if not items:
        raise TwiggyError("CART_EMPTY", "The cart is empty", 409)
    for item in items:
        check_orderable(user, catalog.DISHES[item.dish_id])
    return _cart_out(user, items)


def preview_order(user: User) -> Preview:
    with Session.begin() as db:
        cart = _checked_cart(db, user)
        cid = _new_confirmation(db, user, cart, stage=1)
    message = "Nothing is ordered yet. Show this to the user and call place_order only after they say yes."
    if cart.warnings:
        message += " Tell them: " + "; ".join(cart.warnings) + "."
    return Preview(confirmation_id=cid, expires_in_seconds=CONFIRMATION_TTL_SECONDS, cart=cart,
                   deliver_to=user.address, requires_second_confirmation=cart.total > HIGH_VALUE_LIMIT,
                   message=message)


def place_order(user: User, confirmation_id: str) -> OrderOut:
    global orders_moving
    now = time.time()
    second_id = None
    with Session.begin() as db:
        # Spend the confirmation in one atomic statement, so two parallel calls cannot both succeed.
        spent = db.execute(update(Confirmation).where(
            Confirmation.id == confirmation_id, Confirmation.user_id == user.id,
            Confirmation.used_at.is_(None), Confirmation.expires_at > now).values(used_at=now))
        if spent.rowcount != 1:
            raise TwiggyError("INVALID_CONFIRMATION", "This confirmation id is unknown, expired or already used. "
                              "Nothing was ordered. Call preview_order and ask the user again", 409)
        confirmation = db.get(Confirmation, confirmation_id)
        cart = _checked_cart(db, user)
        if confirmation.cart_hash != _cart_hash(user, cart):
            raise TwiggyError("CART_CHANGED", "The cart or address changed after the preview. Nothing was ordered. "
                              "Call preview_order and ask the user again", 409)
        if cart.total > HIGH_VALUE_LIMIT and confirmation.stage == 1:
            second_id = _new_confirmation(db, user, cart, stage=2)  # commits below, then we refuse
        else:
            order = _create_order(user, cart, now)
            db.add(order)
            db.execute(delete(CartItem).where(CartItem.user_id == user.id))
    if second_id:
        raise TwiggyError("CONFIRM_AGAIN", f"Nothing is ordered yet. The total of ₹{cart.total} is above "
                          f"₹{HIGH_VALUE_LIMIT}, so ask the user a second time. Only if they say yes again, call "
                          f"place_order with confirmation_id={second_id}", 409, confirmation_id=second_id)
    orders_moving = True
    return order_out(order)


# --- Orders and the simulator -----------------------------------------------------------------------

def _create_order(user: User, cart: Cart, now: float) -> Order:
    travel_min = catalog.travel(user, catalog.RESTAURANTS[cart.restaurant_id])[1]
    ready = now + SIM_PREPARE_AFTER + (cart.eta_minutes - travel_min) * SIM_SECONDS_PER_MINUTE
    return Order(id="ORD-" + secrets.token_hex(4).upper(), user_id=user.id, restaurant_id=cart.restaurant_id,
                 items=[line.model_dump() for line in cart.items], total=cart.total, address=user.address,
                 eta_minutes=cart.eta_minutes, status="PLACED", placed_at=now,
                 schedule={"ACCEPTED": now + SIM_ACCEPT_AFTER, "PREPARING": now + SIM_PREPARE_AFTER,
                           "OUT_FOR_DELIVERY": ready, "DELIVERED": ready + travel_min * SIM_SECONDS_PER_MINUTE},
                 history=[{"status": "PLACED", "at": now}])


def advance(order: Order, now: float) -> bool:
    """Move an order through every step that is due. Returns True if the status changed."""
    changed = False
    while order.status in LIFECYCLE[:-1]:
        following = LIFECYCLE[LIFECYCLE.index(order.status) + 1]
        due = order.schedule[following]
        if now < due:
            break
        order.status = following
        order.history = [*order.history, {"status": following, "at": due}]
        changed = True
    return changed


# True while some order is still moving. Lets the simulator and the live stream leave an idle database alone,
# so a free Neon instance can sleep. Starts True to pick up orders left over from before a restart.
orders_moving = True


def advance_all() -> None:
    """One tick of the simulator, run every second by main.py."""
    global orders_moving
    if not orders_moving:
        return
    orders_moving = False  # reset first: an order placed during this tick sets it back to True
    with Session.begin() as db:
        active = db.scalars(select(Order).where(Order.status.in_(LIFECYCLE[:-1])).with_for_update(skip_locked=True))
        for order in active:
            orders_moving = True
            advance(order, time.time())


def _own_order(db, user: User, order_id: str | None) -> Order:
    query = select(Order).where(Order.user_id == user.id).with_for_update()
    if order_id:
        query = query.where(Order.id == order_id.strip().upper())
    order = db.scalar(query.order_by(Order.placed_at.desc()).limit(1))
    if order is None:  # same answer whether it doesn't exist or belongs to someone else
        raise TwiggyError("ORDER_NOT_FOUND", "You have no such order", 404)
    advance(order, time.time())
    return order


def track_order(user: User, order_id: str | None = None) -> OrderOut:
    with Session.begin() as db:
        return order_out(_own_order(db, user, order_id))


def cancel_order(user: User, order_id: str) -> OrderOut:
    with Session.begin() as db:
        order = _own_order(db, user, order_id)
        if order.status not in CANCELLABLE:
            raise TwiggyError("CANNOT_CANCEL", f"The order is {order.status}. "
                              "Orders can be cancelled only before the kitchen starts preparing", 409)
        order.status = "CANCELLED"
        order.history = [*order.history, {"status": "CANCELLED", "at": time.time()}]
        return order_out(order)


def list_orders(user: User, limit: int = 20) -> list[OrderOut]:
    with Session() as db:
        rows = db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc()).limit(limit))
        return [order_out(o) for o in rows]


_MESSAGES = {"PLACED": "Waiting for the restaurant to accept", "ACCEPTED": "The restaurant accepted the order",
             "PREPARING": "The kitchen is cooking", "OUT_FOR_DELIVERY": "On the way",
             "DELIVERED": "Delivered", "CANCELLED": "Cancelled"}


def order_out(o: Order) -> OrderOut:
    history = [HistoryEntry(status=h["status"], at=datetime.fromtimestamp(h["at"], timezone.utc).isoformat())
               for h in o.history]
    return OrderOut(order_id=o.id, status=o.status, restaurant_name=catalog.RESTAURANTS[o.restaurant_id].name,
                    items=[CartLine(**i) for i in o.items], total=o.total, deliver_to=o.address,
                    eta_minutes=o.eta_minutes, can_cancel=o.status in CANCELLABLE, history=history,
                    message=_MESSAGES[o.status])


def usual(user: User) -> dict | None:
    """The dish this user orders most, if they have ordered it at least twice."""
    counts: dict[str, int] = {}
    for order in list_orders(user, 50):
        if order.status != "CANCELLED":
            for line in order.items:
                counts[line.dish_id] = counts.get(line.dish_id, 0) + 1
    if not counts:
        return None
    dish_id, times = max(counts.items(), key=lambda kv: kv[1])
    dish = catalog.DISHES[dish_id]
    if times < 2 or why_blocked(dish, [user.diet], user.allergens):
        return None
    r = catalog.RESTAURANTS[dish.restaurant_id]
    return {"dish_id": dish_id, "dish_name": dish.name, "restaurant_name": r.name, "times": times,
            "is_open": r.is_open and r.city == user.city}
