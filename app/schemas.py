"""Typed outputs shared by the REST API and the MCP tools."""
from typing import Literal

from pydantic import BaseModel, Field

Status = Literal["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"]


class DishOut(BaseModel):
    dish_id: str
    name: str
    price: int = Field(description="Rupees")
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    spice_level: int = Field(description="0 (none) to 5 (very hot)")
    allergens: list[str]
    rating: float
    prep_minutes: int
    eta_minutes: int = Field(description="Preparation plus travel to the user's address")
    allowed: bool = Field(True, description="False if it breaks the user's diet or allergens; it cannot be ordered")
    blocked_reason: str | None = None


class RestaurantOut(BaseModel):
    restaurant_id: str
    name: str
    city: str
    cuisine: str
    description: str = Field(description="Written by Twiggy from verified fields, not by the restaurant")
    rating: float
    is_open: bool
    open_hours: str
    price_band: int
    distance_km: float
    travel_minutes: int


class RestaurantHit(RestaurantOut):
    matching_dishes: int
    top_dishes: list[DishOut]


class HiddenDishes(BaseModel):
    reason: str
    count: int
    example: str
    cuisine: str


class ProfileApplied(BaseModel):
    city: str
    diet: str
    allergens: list[str]
    default_budget: int | None


class SearchResult(BaseModel):
    restaurants: list[RestaurantHit]
    total_restaurants: int
    exact_match: bool = Field(description="False when nothing matched the query and these are the closest names")
    hidden_for_safety: list[HiddenDishes] = Field(
        description="Dishes that matched the request but break the user's diet or allergens")
    profile_applied: ProfileApplied
    note: str


class Menu(BaseModel):
    restaurant: RestaurantOut
    can_order: bool
    dishes: list[DishOut]
    note: str


class CartLine(BaseModel):
    dish_id: str
    name: str
    quantity: int
    unit_price: int
    line_total: int
    spice_level: int
    veg_type: str
    allergens: list[str]


class Cart(BaseModel):
    restaurant_id: str | None
    restaurant_name: str | None
    items: list[CartLine]
    total: int = Field(description="Rupees. There are no extra fees")
    eta_minutes: int | None
    default_budget: int | None
    over_budget: bool
    warnings: list[str]


class Preview(BaseModel):
    confirmation_id: str = Field(description="Pass to place_order, only after the user has said yes to this preview")
    expires_in_seconds: int
    cart: Cart
    deliver_to: str
    requires_second_confirmation: bool = Field(description="True above ₹2,000: the user will be asked again")
    message: str


class HistoryEntry(BaseModel):
    status: Status
    at: str


class OrderOut(BaseModel):
    order_id: str
    status: Status
    restaurant_name: str
    items: list[CartLine]
    total: int
    deliver_to: str
    eta_minutes: int
    can_cancel: bool
    history: list[HistoryEntry]
    message: str
