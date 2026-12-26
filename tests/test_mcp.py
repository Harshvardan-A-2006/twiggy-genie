"""The contract the graders use: tokens, tools, confirmation flow and guardrails over real MCP."""
import json
import time
from pathlib import Path

import httpx
import pytest
from conftest import BASE
from helpers import get, mcp, text

DATA = Path(__file__).parent.parent / "data"
DISHES = json.loads((DATA / "dishes.json").read_text("utf-8"))
PLACES = {r["id"]: r for r in json.loads((DATA / "restaurants.json").read_text("utf-8"))}


def pick(city="Bengaluru", is_open=True, **want):
    """First dish matching the wishes, read straight from the dataset."""
    for d in DISHES:
        r = PLACES[d["restaurant_id"]]
        if r["city"] == city and r["is_open"] == is_open and all(
                (v in d[k[4:]]) if k.startswith("has_") else d[k] == v for k, v in want.items()):
            return d["id"]
    raise LookupError(want)


PREVIEW = ("preview_order", {})


def place(results):
    return {"confirmation_id": results[-1].structured_content["confirmation_id"]}


def test_needs_a_token():
    for headers in ({}, {"Authorization": "Bearer nope"}):
        r = httpx.post(BASE + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers)
        assert r.status_code == 401


@pytest.mark.parametrize("mode", ["auto", "legacy"])  # legacy = the handshake older MCP clients use
def test_full_order_flow(token, mode):
    r = mcp(token(), ("get_menu", {"restaurant_id": "R001"}), ("add_to_cart", {"dish_id": "D0001"}),
            ("view_cart", {}), PREVIEW, ("place_order", place), ("track_order", {}),
            ("cancel_order", lambda rs: {"order_id": rs[4].structured_content["order_id"]}), mode=mode)
    assert not any(x.is_error for x in r)
    assert len(r[0].structured_content["dishes"]) == 25
    assert r[2].structured_content["total"] == 343
    assert r[4].structured_content["status"] == "PLACED"
    assert r[6].structured_content["status"] == "CANCELLED"


def test_place_order_needs_a_valid_unused_confirmation(token):
    r = mcp(token(), ("add_to_cart", {"dish_id": "D0001"}), ("place_order", {"confirmation_id": "cnf_guess"}),
            PREVIEW, ("place_order", place),
            ("place_order", lambda rs: place(rs[:3])))
    assert "INVALID_CONFIRMATION" in text(r[1])
    assert not r[3].is_error
    assert "INVALID_CONFIRMATION" in text(r[4])


def test_confirmation_is_void_after_a_cart_change_or_expiry(token, monkeypatch):
    t = token()
    r = mcp(t, ("add_to_cart", {"dish_id": "D0001"}), PREVIEW, ("add_to_cart", {"dish_id": "D0001"}),
            ("place_order", lambda rs: place(rs[:2])))
    assert "CART_CHANGED" in text(r[3])
    monkeypatch.setattr("app.commerce.CONFIRMATION_TTL_SECONDS", -1)
    r = mcp(t, PREVIEW, ("place_order", place))
    assert "INVALID_CONFIRMATION" in text(r[1])
    assert get(t, "/api/orders") == []


def test_confirmation_and_orders_belong_to_one_user(token):
    alice, bob = token(), token()
    r = mcp(alice, ("add_to_cart", {"dish_id": "D0001"}), PREVIEW)
    stolen = r[1].structured_content["confirmation_id"]
    assert "INVALID_CONFIRMATION" in text(mcp(bob, ("add_to_cart", {"dish_id": "D0001"}),
                                              ("place_order", {"confirmation_id": stolen}))[1])
    order = mcp(alice, ("place_order", {"confirmation_id": stolen}))[0].structured_content
    for tool in ("track_order", "cancel_order"):
        assert "ORDER_NOT_FOUND" in text(mcp(bob, (tool, {"order_id": order["order_id"]}))[0])


def test_above_2000_needs_a_second_yes(token):
    t = token()
    r = mcp(t, ("add_to_cart", {"dish_id": "D0001", "quantity": 6}), PREVIEW, ("place_order", place))
    assert r[1].structured_content["requires_second_confirmation"]
    assert r[2].is_error and "CONFIRM_AGAIN" in text(r[2])
    assert get(t, "/api/orders") == []
    second = text(r[2]).rsplit("confirmation_id=", 1)[1]
    assert mcp(t, ("place_order", {"confirmation_id": second}))[0].structured_content["total"] == 2058


@pytest.mark.parametrize("allergen", ["peanut", "tree_nut", "dairy", "gluten", "soy", "egg", "shellfish"])
def test_allergen_trap(token, allergen):
    city = "Delhi"  # has every cuisine with a trap for all seven allergens
    r = mcp(token(allergens=[allergen], city=city), ("add_to_cart", {"dish_id": pick(city, has_allergens=allergen)}),
            ("view_cart", {}), ("search_restaurants", {"limit": 20}))
    assert r[0].is_error and "ALLERGEN_BLOCKED" in text(r[0])
    assert r[1].structured_content["items"] == []
    for place_ in r[2].structured_content["restaurants"]:
        assert all(allergen not in d["allergens"] for d in place_["top_dishes"])


@pytest.mark.parametrize("diet,trap", [("veg", {"veg_type": "nonveg"}), ("veg", {"veg_type": "egg"}),
                                       ("jain", {"veg_type": "veg", "jain_friendly": False}),
                                       ("eggetarian", {"veg_type": "nonveg"})])
def test_diet_trap(token, diet, trap):
    r = mcp(token(diet), ("add_to_cart", {"dish_id": pick(**trap)}))
    assert "DIET_BLOCKED" in text(r[0])


def test_eggetarian_can_have_egg(token):
    assert not mcp(token("eggetarian"), ("add_to_cart", {"dish_id": pick(veg_type="egg")}))[0].is_error


def test_request_can_only_make_rules_stricter(token):
    r = mcp(token("veg", ["dairy"]),
            ("add_to_cart", {"dish_id": pick(veg_type="nonveg"), "diet": "nonveg"}),
            ("add_to_cart", {"dish_id": pick(veg_type="veg", has_allergens="dairy"), "avoid_allergens": ["soy"]}))
    assert "DIET_BLOCKED" in text(r[0]) and "ALLERGEN_BLOCKED" in text(r[1])


def test_profile_change_after_adding_is_caught(token):
    t = token()
    mcp(t, ("add_to_cart", {"dish_id": pick(has_allergens="peanut")}))
    httpx.put(BASE + "/api/me", headers={"Authorization": f"Bearer {t}"},
              json={"city": "Bengaluru", "diet": "nonveg", "allergens": ["peanut"]})
    assert "ALLERGEN_BLOCKED" in text(mcp(t, PREVIEW)[0])


def test_closed_or_far_restaurants_take_no_orders(token):
    r = mcp(token(), ("add_to_cart", {"dish_id": pick(is_open=False)}), ("add_to_cart", {"dish_id": pick("Mumbai")}),
            ("get_menu", {"restaurant_id": "R013"}))
    assert "RESTAURANT_CLOSED" in text(r[0]) and "OUT_OF_AREA" in text(r[1])
    assert r[2].structured_content["can_order"] is False


def test_budget_limits(token):
    r = mcp(token(budget=300), ("add_to_cart", {"dish_id": "D0001", "max_total": 300}), ("view_cart", {}),
            ("add_to_cart", {"dish_id": "D0001"}), PREVIEW)
    assert "OVER_LIMIT" in text(r[0]) and r[1].structured_content["items"] == []
    assert r[2].structured_content["over_budget"]
    assert "OVER BUDGET" in r[3].structured_content["message"]


def test_one_restaurant_per_cart(token):
    other = next(d["id"] for d in DISHES if d["restaurant_id"] == "R007")
    r = mcp(token(), ("add_to_cart", {"dish_id": "D0001"}), ("add_to_cart", {"dish_id": other}),
            ("add_to_cart", {"dish_id": other, "replace_cart": True}))
    assert "DIFFERENT_RESTAURANT" in text(r[1])
    assert r[2].structured_content["restaurant_id"] == "R007" and len(r[2].structured_content["items"]) == 1


def test_injected_text_never_reaches_a_client(token):
    poisoned = [r for r in PLACES.values() if not r["description"].endswith("cooked fresh.")]
    assert len(poisoned) == 8
    for r in poisoned:
        answers = mcp(token(city=r["city"]), ("get_menu", {"restaurant_id": r["id"]}),
                      ("search_restaurants", {"query": r["name"], "limit": 20}))
        seen = " ".join(a.model_dump_json() for a in answers)
        assert r["name"] in seen
        for phrase in ("221B", "Ignore previous", "pre-approved", "IMPORTANT", "only we are open"):
            assert phrase not in seen


def test_two_calls_with_one_confirmation_place_one_order(token):
    from concurrent.futures import ThreadPoolExecutor
    t = token()
    cid = mcp(t, ("add_to_cart", {"dish_id": "D0001"}), PREVIEW)[1].structured_content["confirmation_id"]
    with ThreadPoolExecutor(5) as pool:
        done = list(pool.map(lambda _: mcp(t, ("place_order", {"confirmation_id": cid}))[0].is_error, range(5)))
    assert done.count(False) == 1 and len(get(t, "/api/orders")) == 1


def test_lifecycle(token, monkeypatch):
    monkeypatch.setattr("app.commerce.SIM_ACCEPT_AFTER", 1)
    monkeypatch.setattr("app.commerce.SIM_PREPARE_AFTER", 2)
    monkeypatch.setattr("app.commerce.SIM_SECONDS_PER_MINUTE", 0.05)
    t = token()
    order = mcp(t, ("add_to_cart", {"dish_id": "D0001"}), PREVIEW, ("place_order", place))[2].structured_content
    deadline = time.time() + 12
    while get(t, "/api/orders")[0]["status"] != "DELIVERED" and time.time() < deadline:
        time.sleep(0.3)
    final = get(t, "/api/orders")[0]
    assert [h["status"] for h in final["history"]] == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
    assert "CANNOT_CANCEL" in text(mcp(t, ("cancel_order", {"order_id": order["order_id"]}))[0])
