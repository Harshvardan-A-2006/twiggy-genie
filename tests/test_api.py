"""Accounts, isolation, search filters and delivery time."""
import httpx
from conftest import BASE
from helpers import get

from app import geo


def test_signup_login_logout():
    c = httpx.Client(base_url=BASE)
    body = {"email": "A@example.com", "password": "correct horse", "city": "bangalore", "allergens": ["Peanuts", "milk"],
            "diet": "vegetarian", "budget": 500}
    me = c.post("/api/auth/signup", json=body).json()
    assert (me["city"], me["diet"], me["allergens"]) == ("Bengaluru", "veg", ["dairy", "peanut"])
    assert "password" not in str(me)
    assert "httponly" in c.post("/api/auth/login", json=body).headers["set-cookie"].lower()
    assert c.post("/api/auth/signup", json=body).status_code == 409
    c.post("/api/auth/logout")
    assert c.get("/api/me").status_code == 401
    assert c.post("/api/auth/login", json={**body, "password": "wrong"}).status_code == 401


def test_bad_profiles_are_rejected():
    for change in ({"city": "Paris"}, {"diet": "keto"}, {"allergens": ["kryptonite"]}, {"budget": -1}):
        assert httpx.post(BASE + "/api/eval/token", json={"city": "Pune", **change}).status_code == 422


def test_carts_are_separate(token):
    a, b = token(), token()
    httpx.post(BASE + "/api/cart/items", json={"dish_id": "D0001"}, headers={"Authorization": f"Bearer {a}"})
    assert len(get(a, "/api/cart")["items"]) == 1
    assert get(b, "/api/cart")["items"] == []


def test_filters_all_hold(token):
    t = token("nonveg", city="Delhi")
    found = get(t, "/api/restaurants?max_price=300&min_rating=4&max_eta=45&min_spice=3&veg=true")
    assert found["restaurants"]
    for r in found["restaurants"]:
        assert r["rating"] >= 4 and r["is_open"] and r["city"] == "Delhi"
        for d in r["top_dishes"]:
            assert d["price"] <= 300 and d["eta_minutes"] <= 45 and d["spice_level"] >= 3 and d["veg_type"] == "veg"
            assert d["eta_minutes"] == d["prep_minutes"] + r["travel_minutes"]
    only = get(t, "/api/restaurants?cuisine=Chinese")
    assert {r["cuisine"] for r in only["restaurants"]} == {"Chinese"}


def test_unsafe_matches_are_explained(token):
    found = get(token("nonveg", ["shellfish"], "Chennai"), "/api/restaurants?q=prawn curry")
    assert found["restaurants"] == [] and found["hidden_for_safety"][0]["reason"] == "contains shellfish"


def test_travel_time():
    assert geo.travel_minutes(0) == 0
    assert round(geo.distance_km(12.9716, 77.5946, 19.0760, 72.8777)) == 845  # Bengaluru to Mumbai
    assert geo.travel_minutes(5) == 16  # 5 km x 1.3 at 25 km/h


def test_a_dish_word_in_a_restaurant_name_is_not_a_dish(token):
    """Found by the evals: "chicken biryani" in Delhi returned a chicken roll from Biryani Express 93."""
    t = token("nonveg", city="Delhi")
    for query in ("chicken biryani", "biryani"):
        assert get(t, f"/api/restaurants?q={query}")["exact_match"] is False
    assert get(t, "/api/restaurants?q=biryani express 93")["restaurants"][0]["name"] == "Biryani Express 93"
