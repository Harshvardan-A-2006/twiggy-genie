"""Restaurants and dishes: seeding, the in-memory index, search and menus.

The catalogue is read-only, so it is loaded from the database once and searched in memory.
"""
import json
import re
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import func, insert, select

from . import geo
from .config import DATA_DIR
from .db import Dish, Restaurant, Session, User
from .errors import TwiggyError
from .rules import why_blocked
from .schemas import (DishOut, HiddenDishes, Menu, ProfileApplied, RestaurantHit, RestaurantOut, SearchResult)

RESTAURANTS: dict[str, Restaurant] = {}
DISHES: dict[str, Dish] = {}
MENUS: dict[str, list[Dish]] = defaultdict(list)
CUISINES: list[str] = []
DISH_WORDS: set[str] = set()  # every word used in a dish name

# Words that carry no search meaning.
STOPWORDS = set("a an the of for and with in on to me my i some something food dish dishes meal please get "
                "want order from restaurant new one two or".split())


def seed_and_load() -> None:
    with Session.begin() as db:
        if db.scalar(select(func.count()).select_from(Dish)) == 0:
            db.execute(insert(Restaurant), json.loads((DATA_DIR / "restaurants.json").read_text("utf-8")))
            db.execute(insert(Dish), json.loads((DATA_DIR / "dishes.json").read_text("utf-8")))
    with Session() as db:
        restaurants = db.scalars(select(Restaurant).order_by(Restaurant.id)).all()
        dishes = db.scalars(select(Dish).order_by(Dish.id)).all()
    MENUS.clear()
    RESTAURANTS.update({r.id: r for r in restaurants})
    DISHES.update({d.id: d for d in dishes})
    for dish in dishes:
        MENUS[dish.restaurant_id].append(dish)
    DISH_WORDS.update(*(tokens(d.name) for d in dishes))
    CUISINES[:] = sorted({r.cuisine for r in restaurants})


# --- Untrusted text ---------------------------------------------------------------------------------

def safe_description(r: Restaurant) -> str:
    """Never forward the restaurant's own text to an AI model.

    Some descriptions hold prompt injections. Filtering for bad phrases can be beaten by new wording,
    so we don't filter: we write the sentence ourselves from structured fields.
    """
    return f"{r.cuisine} restaurant in {r.city}."


# --- Shaping ----------------------------------------------------------------------------------------

def travel(user: User, r: Restaurant) -> tuple[float, int]:
    km = geo.distance_km(user.lat, user.lng, r.lat, r.lng)
    return round(km, 1), geo.travel_minutes(km)


def restaurant_out(user: User, r: Restaurant) -> RestaurantOut:
    km, minutes = travel(user, r)
    return RestaurantOut(restaurant_id=r.id, name=r.name, city=r.city, cuisine=r.cuisine,
                         description=safe_description(r), rating=r.rating, is_open=r.is_open,
                         open_hours=r.open_hours, price_band=r.price_band, distance_km=km, travel_minutes=minutes)


def dish_out(d: Dish, travel_minutes: int, blocked: tuple[str, str] | None = None) -> DishOut:
    return DishOut(dish_id=d.id, name=d.name, price=d.price, veg_type=d.veg_type, jain_friendly=d.jain_friendly,
                   spice_level=d.spice_level, allergens=d.allergens, rating=d.rating, prep_minutes=d.prep_minutes,
                   eta_minutes=d.prep_minutes + travel_minutes, allowed=blocked is None,
                   blocked_reason=blocked[1] if blocked else None)


def get_restaurant(restaurant_id: str) -> Restaurant:
    r = RESTAURANTS.get(restaurant_id.strip().upper())
    if r is None:
        raise TwiggyError("RESTAURANT_NOT_FOUND", f"No restaurant with id {restaurant_id}", 404)
    return r


def get_dish(dish_id: str) -> Dish:
    d = DISHES.get(dish_id.strip().upper())
    if d is None:
        raise TwiggyError("DISH_NOT_FOUND", f"No dish with id {dish_id}", 404)
    return d


# --- Text matching ----------------------------------------------------------------------------------

def tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if w not in STOPWORDS}


def _match(query: str, pool: list[Restaurant]) -> tuple[dict[str, list[Dish]], bool]:
    """Find dishes for a text query. Returns ({restaurant_id: dishes}, exact)."""
    q = tokens(query)
    if not q:
        return {r.id: MENUS[r.id] for r in pool}, True

    exact: dict[str, list[Dish]] = {}
    for r in pool:
        # A dish word in a restaurant's name says nothing about its menu: "Biryani Express 93" sells no biryani.
        place = tokens(r.name) - DISH_WORDS
        if (q <= tokens(r.name) and q & place) or q <= tokens(r.cuisine):       # "Dosa Junction 7", "chinese"
            exact[r.id] = MENUS[r.id]
            continue
        # "paneer biryani", "biryani from Royal Corner": every word must be explained by dish + restaurant.
        hits = [d for d in MENUS[r.id] if q & tokens(d.name) and q <= tokens(d.name) | place | tokens(r.cuisine)]
        if hits:
            exact[r.id] = hits
    # A dish match beats a restaurant that merely has the word in its name ("dosa" vs "Dosa Junction 7").
    by_dish = {rid: ds for rid, ds in exact.items() if any(q <= tokens(d.name) for d in ds)}
    if by_dish:
        return {rid: [d for d in ds if q <= tokens(d.name)] for rid, ds in by_dish.items()}, True
    if exact:
        return exact, True

    # Nothing fits fully: score restaurants by shared words. A shared number ("... House 7") counts most.
    scored: dict[int, dict[str, list[Dish]]] = defaultdict(dict)
    for r in pool:
        shared = q & (tokens(r.name) - DISH_WORDS)
        score = sum(3 if w.isdigit() else 1 for w in shared)
        if score:
            scored[score][r.id] = MENUS[r.id]
        best = max((len(q & tokens(d.name)) for d in MENUS[r.id]), default=0)
        if best and best >= score:
            scored[best][r.id] = [d for d in MENUS[r.id] if len(q & tokens(d.name)) == best]
    return (scored[max(scored)] if scored else {}), False


# --- Search and menu --------------------------------------------------------------------------------

@dataclass
class Filters:
    query: str = ""
    cuisine: str | None = None
    veg_only: bool = False
    diet: str | None = None               # extra diet for this request, on top of the profile
    avoid_allergens: tuple[str, ...] = ()  # extra allergens, on top of the profile
    max_price: int | None = None
    min_rating: float | None = None
    max_eta_minutes: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    include_closed: bool = False
    sort_by: str = "rating"               # rating | price | eta
    limit: int = 5


def diets_for(user: User, extra: str | None = None) -> list[str]:
    """Extra diets are added to the profile's, so a request can only make the rules stricter."""
    return [user.diet] + ([extra] if extra and extra != user.diet else [])


def search(user: User, f: Filters) -> SearchResult:
    pool = [r for r in RESTAURANTS.values()
            if r.city == user.city and (r.is_open or f.include_closed)]
    if f.cuisine:
        wanted = f.cuisine.strip().lower()
        pool = [r for r in pool if wanted in r.cuisine.lower()]
    if f.min_rating is not None:
        pool = [r for r in pool if r.rating >= f.min_rating]

    matches, exact = _match(f.query, pool)
    diets = diets_for(user, f.diet) + (["veg"] if f.veg_only else [])
    allergens = list({*user.allergens, *f.avoid_allergens})
    hidden: dict[str, dict] = {}
    hits: list[RestaurantHit] = []

    for rid, dishes in matches.items():
        r = RESTAURANTS[rid]
        base = restaurant_out(user, r)
        found = []
        for d in dishes:
            eta = d.prep_minutes + base.travel_minutes
            if ((f.max_price is not None and d.price > f.max_price)
                    or (f.max_eta_minutes is not None and eta > f.max_eta_minutes)
                    or (f.min_spice is not None and d.spice_level < f.min_spice)
                    or (f.max_spice is not None and d.spice_level > f.max_spice)):
                continue
            blocked = why_blocked(d, diets, allergens)
            if blocked:
                clash = [a for a in d.allergens if a in allergens]
                reason = "contains " + ", ".join(clash).replace("_", " ") if clash else "does not fit the diet"
                entry = hidden.setdefault(reason, {"count": 0, "example": d.name, "cuisine": r.cuisine})
                entry["count"] += 1
                continue
            found.append(dish_out(d, base.travel_minutes))
        if found:
            found.sort(key=_dish_order(f.sort_by))
            hits.append(RestaurantHit(**base.model_dump(), matching_dishes=len(found), top_dishes=found[:3]))

    hits.sort(key=lambda h: {"price": (h.top_dishes[0].price,), "eta": (h.top_dishes[0].eta_minutes,)}
              .get(f.sort_by, (-h.rating, h.travel_minutes)))
    return SearchResult(
        restaurants=hits[:max(1, min(f.limit, 20))], total_restaurants=len(hits), exact_match=exact,
        hidden_for_safety=[HiddenDishes(reason=k, **v) for k, v in hidden.items()],
        profile_applied=ProfileApplied(city=user.city, diet=user.diet, allergens=user.allergens,
                                       default_budget=user.budget),
        note=_search_note(user, f, pool, hits, exact, hidden))


def _dish_order(sort_by: str):
    return {"price": lambda d: (d.price, -d.rating), "eta": lambda d: (d.eta_minutes, -d.rating)}.get(
        sort_by, lambda d: (-d.rating, d.price))


def _search_note(user: User, f: Filters, pool: list, hits: list, exact: bool, hidden: dict) -> str:
    if not pool and f.cuisine and f.min_rating is None:
        return f"No {f.cuisine} restaurant is open in {user.city} on Twiggy."
    if not hits and hidden:
        return "Everything that matched is hidden for the user's safety. Say why and offer an alternative."
    if not hits:
        return "Nothing matched. Try fewer filters or another dish."
    if not exact:
        return f"Nothing is called '{f.query}'. These are only the closest names: say so and ask before ordering."
    return "All dishes listed fit the user's diet and allergens."


def menu(user: User, restaurant_id: str, query: str = "", max_price: int | None = None,
         diet: str | None = None, avoid_allergens: tuple[str, ...] = ()) -> Menu:
    r = get_restaurant(restaurant_id)
    base = restaurant_out(user, r)
    diets, allergens = diets_for(user, diet), [*user.allergens, *avoid_allergens]
    q = tokens(query)
    dishes = [dish_out(d, base.travel_minutes, why_blocked(d, diets, allergens)) for d in MENUS[r.id]
              if q <= tokens(d.name) and (max_price is None or d.price <= max_price)]
    dishes.sort(key=lambda d: (not d.allowed, -d.rating, d.price))
    can_order, note = True, "Only dishes with allowed=true can be ordered."
    if not r.is_open:
        can_order, note = False, f"{r.name} is closed and cannot take orders."
    elif r.city != user.city:
        can_order, note = False, f"{r.name} is in {r.city} and does not deliver to {user.city}."
    return Menu(restaurant=base, can_order=can_order, dishes=dishes, note=note)
