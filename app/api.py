"""REST API used by the web app, plus the test-token endpoint."""
import asyncio
import json
import time
from collections import defaultdict, deque
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field

from . import auth, catalog, commerce, geo
from .agent import genie, llm, policy
from .config import TOKEN_TTL_SECONDS
from .db import User
from .errors import TwiggyError
from .rules import ALLERGENS, DIETS, normalise_allergens
from .schemas import Cart, Menu, OrderOut, Preview, SearchResult

router = APIRouter(prefix="/api")
COOKIE = "twiggy_session"


# --- Who is calling ---------------------------------------------------------------------------------

def request_token(request: Request) -> str | None:
    return auth.bearer(request.headers.get("authorization")) or request.cookies.get(COOKIE)


def current_user(request: Request) -> User:
    user = auth.user_for_token(request_token(request) or "")
    if user is None:
        raise TwiggyError("UNAUTHORIZED", "Please log in", 401)
    return user


Me = Annotated[User, Depends(current_user)]
_attempts: dict[str, deque] = defaultdict(deque)


def rate_limit(request: Request, bucket: str, limit: int, seconds: int = 60) -> None:
    """Small in-memory limiter. Enough for one instance; use Redis for several."""
    calls = _attempts[f"{bucket}:{request.client.host if request.client else ''}"]
    now = time.time()
    while calls and calls[0] < now - seconds:
        calls.popleft()
    if len(calls) >= limit:
        raise TwiggyError("SLOW_DOWN", "Too many attempts. Wait a minute and try again", 429)
    calls.append(now)


# --- Auth and profile -------------------------------------------------------------------------------

class ProfileIn(BaseModel):
    city: str = "Bengaluru"
    diet: str = "veg"
    allergens: list[str] = []
    budget: int | None = Field(None, ge=1, le=100000)
    address: str = Field("", max_length=300)
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)

    def fields(self) -> dict:
        return auth.profile_fields(self.city, self.diet, self.allergens, self.budget, self.address,
                                   self.lat, self.lng)


class SignupIn(ProfileIn):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    name: str = Field("", max_length=80)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=128)


def _start_session(request: Request, response: Response, user: User) -> dict:
    # HttpOnly keeps the token away from page scripts; SameSite=Lax stops other sites from using it.
    response.set_cookie(COOKIE, auth.issue_token(user.id, "web"), max_age=TOKEN_TTL_SECONDS, httponly=True,
                        samesite="lax", secure=request.url.scheme == "https")
    return public_profile(user)


def public_profile(u: User) -> dict:
    return {"name": u.name, "email": u.email, "city": u.city, "address": u.address, "lat": u.lat, "lng": u.lng,
            "diet": u.diet, "allergens": u.allergens, "budget": u.budget}


@router.post("/auth/signup", status_code=201)
def signup(body: SignupIn, request: Request, response: Response) -> dict:
    rate_limit(request, "signup", 20)
    return _start_session(request, response, auth.create_user(body.fields(), body.email, body.password, body.name))


@router.post("/auth/guest", status_code=201)
def guest(body: ProfileIn, request: Request, response: Response) -> dict:
    """Try the app without an email. The guest gets a normal, separate user with their own cart."""
    rate_limit(request, "guest", 20)
    return _start_session(request, response, auth.create_user(body.fields(), name="Guest"))


@router.post("/auth/login")
def login(body: LoginIn, request: Request, response: Response) -> dict:
    rate_limit(request, "login", 10)
    return _start_session(request, response, auth.login(body.email, body.password))


@router.post("/auth/logout")
def logout(request: Request, response: Response) -> dict:
    if token := request_token(request):
        auth.revoke_token(token)
    response.delete_cookie(COOKIE)
    return {"ok": True}


@router.get("/me")
def me(user: Me) -> dict:
    return public_profile(user)


@router.put("/me")
def update_me(body: ProfileIn, user: Me) -> dict:
    return public_profile(auth.update_profile(user.id, body.fields()))


@router.post("/me/mcp-token")
def mcp_token(user: Me) -> dict:
    """A separate token for Claude Desktop, Cursor and other MCP clients."""
    return {"token": auth.issue_token(user.id, "mcp")}


@router.post("/eval/token")
def eval_token(body: ProfileIn, request: Request) -> dict:
    """Required contract: create a fresh user with this profile and return an MCP bearer token."""
    rate_limit(request, "eval", 300)
    return {"token": auth.issue_token(auth.create_user(body.fields()).id, "eval")}


@router.get("/meta")
def meta() -> dict:
    return {"cities": geo.CITY_CENTRES, "allergens": ALLERGENS, "diets": DIETS, "cuisines": catalog.CUISINES,
            "llm": [p.name for p in llm.providers()]}


# --- Commerce ---------------------------------------------------------------------------------------

@router.get("/restaurants")
def restaurants(user: Me, q: str = "", cuisine: str | None = None, veg: bool = False, max_price: int | None = None,
                min_rating: float | None = None, max_eta: int | None = None, min_spice: int | None = None,
                max_spice: int | None = None, avoid: str = "", include_closed: bool = False,
                sort_by: Literal["rating", "price", "eta"] = "rating", limit: int = 20) -> SearchResult:
    return catalog.search(user, catalog.Filters(
        query=q, cuisine=cuisine, veg_only=veg, max_price=max_price, min_rating=min_rating, max_eta_minutes=max_eta,
        min_spice=min_spice, max_spice=max_spice, include_closed=include_closed, sort_by=sort_by, limit=limit,
        avoid_allergens=tuple(normalise_allergens(avoid.split(",")))))


@router.get("/restaurants/{restaurant_id}/menu")
def menu(restaurant_id: str, user: Me) -> Menu:
    return catalog.menu(user, restaurant_id)


class CartItemIn(BaseModel):
    dish_id: str
    quantity: int = 1
    mode: Literal["add", "set"] = "add"
    replace_cart: bool = False


@router.get("/cart")
def cart(user: Me) -> Cart:
    return commerce.view_cart(user)


@router.post("/cart/items")
def cart_add(body: CartItemIn, user: Me) -> Cart:
    return commerce.add_to_cart(user, body.dish_id, body.quantity, body.mode, body.replace_cart)


@router.delete("/cart")
def cart_clear(user: Me) -> Cart:
    return commerce.clear_cart(user)


@router.post("/orders/preview")
def preview(user: Me) -> Preview:
    return commerce.preview_order(user)


class PlaceIn(BaseModel):
    confirmation_id: str


@router.post("/orders", status_code=201)
def place(body: PlaceIn, user: Me) -> OrderOut:
    return commerce.place_order(user, body.confirmation_id)


@router.get("/orders")
def orders(user: Me) -> list[OrderOut]:
    return commerce.list_orders(user)


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


@router.get("/orders/stream")
async def order_stream(request: Request, user: Me) -> StreamingResponse:
    """Push every status change of the user's orders. The chat shows them as they arrive."""
    async def events():
        seen = {o.order_id: o.status for o in await asyncio.to_thread(commerce.list_orders, user)}
        ticks, was_moving = 0, True
        yield ": connected\n\n"
        while not await request.is_disconnected():
            moving = commerce.orders_moving
            if moving or was_moving:  # one extra look after the last order stops, to catch its final status
                for o in await asyncio.to_thread(commerce.list_orders, user, 5):
                    if seen.get(o.order_id) != o.status:
                        seen[o.order_id] = o.status
                        yield _sse({"type": "order_status", "order": o.model_dump()})
            was_moving = moving
            ticks += 1
            if ticks % 15 == 0:
                yield ": keep-alive\n\n"
            await asyncio.sleep(1)
    return StreamingResponse(events(), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.get("/orders/{order_id}")
def order(order_id: str, user: Me) -> OrderOut:
    return commerce.track_order(user, order_id)


@router.post("/orders/{order_id}/cancel")
def cancel(order_id: str, user: Me) -> OrderOut:
    return commerce.cancel_order(user, order_id)


# --- Genie ------------------------------------------------------------------------------------------

class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=1000)


@router.post("/chat")
async def chat(body: ChatIn, request: Request, user: Me) -> StreamingResponse:
    rate_limit(request, "chat", 240)

    async def events():
        async for event in genie.chat(user, request_token(request), body.message):
            yield _sse(event)
    return StreamingResponse(events(), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.get("/chat/history")
def chat_history(user: Me) -> list[dict]:
    return genie.load(user.id)[0]


@router.delete("/chat")
def chat_reset(user: Me) -> dict:
    genie.reset(user.id)
    return {"ok": True}


@router.get("/suggestions")
def suggestions(user: Me) -> dict:
    return {"usual": commerce.usual(user), "chips": policy.time_of_day_chips(user)}
