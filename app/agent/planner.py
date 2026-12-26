"""Built-in planner: orders food with the same MCP tools but without an LLM.

It answers when no API key is set or every LLM provider is down or rate limited, so the live link always works.
"""
import re

from .. import catalog
from ..rules import ALLERGEN_WORDS
from . import policy
from .tools import ToolFailed, Toolbox, option

GENERIC = {"rice", "curry", "masala", "chicken", "salad", "bowl", "fry", "veg", "fried"}


async def answer(request: policy.Request, tools: Toolbox, state: dict, usual: dict | None) -> str:
    """Do what the request asks and return the reply. genie.py adds the order preview."""
    t = request.text.lower()
    try:
        if policy.CANCEL.search(t) and "cart" not in t:
            order = await tools.call("track_order")
            order = await tools.call("cancel_order", order_id=order["order_id"])
            return f"Done. Order {order['order_id']} from {order['restaurant_name']} is cancelled."
        if policy.TRACK.search(t) and not request.dish:
            o = await tools.call("track_order")
            return f"Order {o['order_id']} from {o['restaurant_name']}: {o['message'].lower()}."
        if policy.USUAL.search(t) and not request.dish:
            return await _usual(tools, usual)
        if tools.cart["items"]:
            edited = await _edit(request, t, tools)
            if edited:
                return edited
            if policy.SHOW_CART.search(t):
                return "Here is your cart."
        picked = _pick_option(request, t, state)
        if picked:
            return await _add(tools, picked, request.quantity or state.get("offered_quantity") or 1)
        return await _find_and_add(request, tools)
    except ToolFailed as e:
        return _explain(e)


def _explain(e: ToolFailed) -> str:
    if e.code == "ORDER_NOT_FOUND":
        return "You have no orders yet."
    return str(e).split(":", 1)[-1].strip().rstrip(".") + "."


async def _add(tools: Toolbox, dish: dict, quantity: int) -> str:
    before = tools.cart
    other = before["items"] and before["restaurant_id"] != dish["restaurant_id"]
    await tools.call("add_to_cart", dish_id=dish["dish_id"], quantity=quantity, replace_cart=bool(other) or None)
    count = f"{quantity} × " if quantity > 1 else ""
    text = f"I added {count}{dish['name']} from {dish['restaurant']} (₹{dish['price']}, spice {dish['spice']}/5)."
    return text + (f" It replaces your cart from {before['restaurant_name']}." if other else "")


def _pick_option(request: policy.Request, t: str, state: dict) -> dict | None:
    """'the second one', or the name of a dish that was just offered."""
    options = state.get("options") or []
    if state.get("offered") and options:
        for i, pattern in enumerate((r"first|1st|1|pehla|either|this one|that one|yes|ok", r"second|2nd|2|dusra",
                                     r"third|3rd|3|teesra")):
            if i < len(options) and re.search(rf"^\W*(?:the |option |number )?(?:{pattern})\b", t):
                request.quantity = None  # the number chose an option, it isn't a quantity
                return options[i]
        q = catalog.tokens(request.dish)
        return next((o for o in options if q and q <= catalog.tokens(o["name"])), None)
    return None


async def _usual(tools: Toolbox, usual: dict | None) -> str:
    if not usual:
        return "You don't have a usual yet. Order something twice and I'll remember it."
    if not usual["is_open"]:
        return f"Your usual is {usual['dish_name']}, but {usual['restaurant_name']} can't deliver to you right now."
    dish = catalog.DISHES[usual["dish_id"]]
    return "Your usual, then. " + await _add(tools, {
        "dish_id": dish.id, "restaurant_id": dish.restaurant_id, "name": dish.name, "price": dish.price,
        "spice": dish.spice_level, "restaurant": usual["restaurant_name"]}, 1)


# --- Finding a new dish -----------------------------------------------------------------------------

def _filters(r: policy.Request) -> dict:
    per_dish = r.max_total // r.quantity if r.max_total and r.quantity else r.max_total
    return {"max_price": per_dish, "max_eta_minutes": r.max_eta, "min_rating": r.min_rating,
            "min_spice": r.min_spice, "max_spice": r.max_spice, "sort_by": "price" if r.cheap else None}


async def finish(r: policy.Request, tools: Toolbox) -> str | None:
    """Add the best match for a clear request that the LLM answered with a question instead.

    Returns None, and changes nothing, if what the user asked for isn't available: then the LLM's reply stands.
    """
    offered_by_llm = tools.state.get("options")
    try:
        found = await tools.call("search_restaurants", query=f"{r.dish} {r.restaurant}".strip(),
                                 cuisine=None if r.dish else r.cuisine, limit=10, **_filters(r))
        if found["restaurants"] and found["exact_match"]:
            return await _add(tools, _best(r, found), r.quantity or 1)
    except ToolFailed:
        pass
    tools.state["options"] = offered_by_llm
    return None


def _best(r: policy.Request, found: dict) -> dict:
    restaurants = found["restaurants"]
    if not (r.dish or r.restaurant or r.dessert_ok):  # "dinner" or "something spicy" shouldn't bring a sweet
        restaurants = [x for x in restaurants if x["cuisine"] != "Desserts"] or restaurants
    return option(restaurants[0]["top_dishes"][0], restaurants[0])


async def _find_and_add(r: policy.Request, tools: Toolbox) -> str:
    query = f"{r.dish} {r.restaurant}".strip()
    cuisine = None if r.dish else r.cuisine
    found = await tools.call("search_restaurants", query=query, cuisine=cuisine, limit=10, **_filters(r))
    tools.state["offered_quantity"] = r.quantity

    if not found["restaurants"]:
        return await _alternative(r, found, tools)
    if not found["exact_match"]:
        return (f"I couldn't find \"{query}\". The closest I have is {_offer(tools, found)}. "
                "Would you like one of these?")
    return await _add(tools, _best(r, found), r.quantity or 1)


async def _alternative(r: policy.Request, found: dict, tools: Toolbox) -> str:
    """Nothing safe matched: say why, then offer something close without adding it."""
    hidden = found["hidden_for_safety"]
    want = r.dish or (f"{r.cuisine} food" if r.cuisine else "that")
    if hidden:
        h = hidden[0]
        why = f"I can't order {want} for you: {h['example']} {h['reason']}." if "contains" in h["reason"] else \
            f"I can't order {want} for you: it {h['reason']} in your profile."
    elif found["note"].startswith("No "):  # "No Desserts restaurant is open in Mumbai on Twiggy."
        why = found["note"]
    else:
        limits = " within those limits" if any(v for k, v in _filters(r).items() if k != "sort_by") else ""
        why = f"I couldn't find {want if want != 'that' else 'anything'} near you right now{limits}."

    # Try the same dish without its unsafe word, then the same cuisine, then relax the time and spice limits.
    safe_words = [w for w in r.dish.split() if w not in ALLERGEN_WORDS and w not in GENERIC]
    f = _filters(r)
    attempts = [{"query": " ".join(safe_words), **f}] if safe_words and safe_words != r.dish.split() else []
    if hidden:
        attempts.append({"cuisine": hidden[0]["cuisine"], **f})
    if r.cuisine or r.dish:
        attempts.append({"query": r.dish, "cuisine": r.cuisine if not r.dish else None,
                         "max_price": f["max_price"]})
    attempts += [f | {"max_eta_minutes": None}, {"max_price": f["max_price"]}, {}]
    tried = [{"query": r.dish, "cuisine": None if r.dish else r.cuisine, **f}]
    for args in attempts:
        args = {k: v for k, v in args.items() if v}
        if args in [{k: v for k, v in done.items() if v} for done in tried]:
            continue
        tried.append(args)
        other = await tools.call("search_restaurants", **args)
        if other["restaurants"] and other["exact_match"]:
            return f"{why} You could have {_offer(tools, other)}. Which one would you like?"
    if limit := tools.max_total:  # nothing at all at this price: show the cheapest, and let the user decide
        tools.max_total = None
        other = await tools.call("search_restaurants", sort_by="price")
        if other["restaurants"]:
            return (f"{why} Nothing else near you fits ₹{limit} either. The cheapest are {_offer(tools, other)}. "
                    "Would you like one of these?")
    return why + " Try another dish."


def _offer(tools: Toolbox, found: dict) -> str:
    """Name up to three different dishes, and keep exactly those as the options to choose from."""
    chosen, names = [], set()
    for restaurant in found["restaurants"]:
        for d in restaurant["top_dishes"]:
            base = re.sub(r"\s*\((?:Combo|Large|Regular|Special)\)$", "", d["name"])
            if base not in names and len(chosen) < 3:
                names.add(base)
                chosen.append(option(d, restaurant))
    tools.state["options"], tools.state["offered"] = chosen, True
    return "; ".join(f"({i}) {o['name']} from {o['restaurant']}, ₹{o['price']}" for i, o in enumerate(chosen, 1))


# --- Editing the cart -------------------------------------------------------------------------------

def _line_for(words: str, cart: dict) -> dict:
    """The cart line the user means; the latest one if they don't say."""
    q = catalog.tokens(words)
    scored = [(len(q & catalog.tokens(line["name"])), i, line) for i, line in enumerate(cart["items"])]
    return max(scored, key=lambda s: s[:2])[2]


async def _edit(r: policy.Request, t: str, tools: Toolbox) -> str | None:
    cart = tools.cart
    if re.search(r"\b(clear|empty)\b", t):
        for line in cart["items"]:
            await tools.call("add_to_cart", dish_id=line["dish_id"], quantity=0, mode="set")
        return "Your cart is empty now."

    if m := re.search(r"\b(?:swap|replace|change)\s+(?:the |my )?(.+?)\s+(?:for|with|to)\s+(.+)", t):
        return await _swap(_line_for(m[1], cart), m[2], tools)
    if re.search(r"\b(less spicy|milder|kam teekha|something else|something less)\b", t):
        return await _swap(_line_for(r.dish, cart), t, tools)

    if re.search(r"\b(remove|delete|hatao)\b", t):
        line = _line_for(r.dish, cart)
        await tools.call("add_to_cart", dish_id=line["dish_id"], quantity=0, mode="set")
        return f"I removed {line['name']}."

    if re.search(r"\b(one more|ek aur|another)\b", t) and not r.dish:
        line = _line_for("", cart)
        await tools.call("add_to_cart", dish_id=line["dish_id"], quantity=1)
        return f"One more {line['name']}: that makes {line['quantity'] + 1}."
    if r.quantity and (re.search(r"\bmake (?:it|that|the)\b", t) or not r.is_concrete()):
        line = _line_for(r.dish, cart)
        await tools.call("add_to_cart", dish_id=line["dish_id"], quantity=r.quantity, mode="set")
        return f"Done: {r.quantity} × {line['name']}."

    if re.search(r"\b(add|also|too|bhi|with it)\b", t) and r.dish:  # keep the order in one restaurant
        menu = await tools.call("get_menu", restaurant_id=cart["restaurant_id"], query=r.dish)
        dish = next((d for d in menu["dishes"] if d["allowed"]), None)
        if dish:
            await tools.call("add_to_cart", dish_id=dish["dish_id"], quantity=r.quantity or 1)
            return f"I added {dish['name']} (₹{dish['price']})."
        blocked = f" that suits you: {menu['dishes'][0]['blocked_reason']}" if menu["dishes"] else ""
        return f"{cart['restaurant_name']} has no {r.dish}{blocked}. One order can only come from one restaurant."
    return None


async def _swap(line: dict, target: str, tools: Toolbox) -> str:
    """Replace one line with another dish from the same restaurant."""
    want = policy.parse(target)
    menu = await tools.call("get_menu", restaurant_id=tools.cart["restaurant_id"])
    base = catalog.tokens(line["name"]) - {"combo", "large", "regular", "special"}
    dishes = [d for d in menu["dishes"] if d["allowed"] and not base <= catalog.tokens(d["name"])]
    less_spicy = bool(re.search(r"less|mild|kam", target))
    if less_spicy:
        dishes = [d for d in dishes if d["spice_level"] < line["spice_level"]]
    elif want.min_spice is not None:
        dishes = [d for d in dishes if d["spice_level"] > line["spice_level"]]
    if want.dish and not less_spicy:
        dishes = [d for d in dishes if catalog.tokens(want.dish) <= catalog.tokens(d["name"])]
    if not dishes:
        return (f"{tools.cart['restaurant_name']} has nothing like that which suits you. "
                "Shall I look at other restaurants instead?")
    new = min(dishes, key=lambda d: (abs(d["price"] - line["unit_price"]) > 150, -d["rating"]))
    # Add first, then remove: if the new dish is refused, the cart is still what it was.
    await tools.call("add_to_cart", dish_id=new["dish_id"], quantity=line["quantity"])
    await tools.call("add_to_cart", dish_id=line["dish_id"], quantity=0, mode="set")
    return (f"I swapped {line['name']} (spice {line['spice_level']}/5) for {new['name']} "
            f"(spice {new['spice_level']}/5, ₹{new['price']}).")
