"""Conversations, with the built-in planner and with a scripted fake LLM."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from helpers import chat, get

from app.agent import policy


def orders(t):
    return get(t, "/api/orders")


def test_multi_turn_edit_then_yes(token):
    t = token("veg", ["peanut"])
    first = chat(t, "order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian")
    cart = get(t, "/api/cart")
    assert 0 < cart["total"] <= 300 and cart["eta_minutes"] <= 30 and cart["items"][0]["spice_level"] >= 4
    assert any(e["type"] == "preview" for e in first["events"]) and orders(t) == []
    chat(t, "make it two")
    assert get(t, "/api/cart")["items"][0]["quantity"] == 2
    chat(t, "swap the dosa for something less spicy")
    swapped = get(t, "/api/cart")["items"]
    assert len(swapped) == 1 and swapped[0]["spice_level"] < 4 and swapped[0]["quantity"] == 2
    assert orders(t) == []
    chat(t, "yes")
    assert len(orders(t)) == 1


def test_yes_does_not_confirm_an_old_preview(token):
    t = token("nonveg", ["shellfish"], "Chennai")
    chat(t, "chicken biryani")
    chat(t, "I want prawn curry")   # Genie now offers alternatives
    chat(t, "yes")                  # answers that question; must not place the biryani
    assert orders(t) == []


def test_asks_once_then_acts(token):
    t = token("veg", city="Delhi")
    assert chat(t, "something nice")["text"].endswith("?")
    assert get(t, "/api/cart")["items"] == []
    chat(t, "spicy, under 250")
    assert 0 < get(t, "/api/cart")["total"] <= 250


def test_allergy_said_in_chat_is_enforced(token):
    t = token("veg", city="Mumbai")  # the profile has no allergies
    chat(t, "I'm allergic to dairy, get me a dessert")
    assert all("dairy" not in i["allergens"] for i in get(t, "/api/cart")["items"])


def test_usual(token):
    t = token("veg")
    for _ in range(2):
        chat(t, "idli sambar")
        chat(t, "yes")
    assert "usual" in chat(t, "order my usual")["text"].lower()
    assert "Idli" in get(t, "/api/cart")["items"][0]["name"]


@pytest.mark.parametrize("text,check", [
    ("kuch teekha 300 ke andar", lambda r: r.min_spice == 4 and r.max_total == 300 and r.hinglish),
    ("bina doodh ke meetha", lambda r: r.avoid == ["dairy"] and r.cuisine == "Desserts"),
    ("do biryani mangao", lambda r: r.quantity == 2 and r.dish == "biryani"),
    ("how do I order", lambda r: r.quantity is None),
    ("vegan dinner", lambda r: r.diet == "veg" and "dairy" in r.avoid),
    ("non-veg thali", lambda r: r.diet is None),
    ("dinner without nuts under rs 250", lambda r: r.avoid == ["peanut", "tree_nut"] and r.max_total == 250),
    ("biryani in 30 minutes", lambda r: r.max_eta == 30 and r.max_total is None),
    ("order 10 paneer biryanis", lambda r: r.quantity == 10),
])
def test_parse(text, check):
    assert check(policy.parse(text)), policy.parse(text)


@pytest.mark.parametrize("text,yes", [("yes", True), ("Yes please!", True), ("haan kar do", True), ("ok, place it", True),
                                      ("yes but make it two", False), ("yesterday's order", False), ("no", False),
                                      ("don't order it", False)])
def test_only_a_clear_yes_counts(text, yes):
    action, _ = policy.decide(text, {"pending": "cnf_x"}, {"items": [1]})
    assert (action == "confirm") is yes


# --- The LLM path, against a local fake that speaks the OpenAI streaming format ---

@pytest.fixture
def fake_llm(monkeypatch):
    script, seen = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            step = script.pop(0) if script else {"status": 429}
            self.send_response(step.get("status", 200))
            self.end_headers()
            if step.get("status"):
                return
            deltas = [{"content": c} for c in step.get("text", "")]
            for i, (name, args) in enumerate(step.get("calls", [])):
                raw = json.dumps(args)
                deltas.append({"tool_calls": [{"index": i, "id": f"c{len(seen)}_{i}", "function": {"name": name, "arguments": raw[:5]},
                                               "extra_content": {"google": {"thought_signature": "sig"}}}]})
                deltas.append({"tool_calls": [{"index": i, "function": {"arguments": raw[5:]}}]})
            for d in deltas:
                self.wfile.write(f"data: {json.dumps({'choices': [{'delta': d}]})}\n\n".encode())
            usage = {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
            self.wfile.write(f"data: {json.dumps(usage)}\n\ndata: [DONE]\n\n".encode())

        def log_message(self, *_):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GROQ_BASE_URL", f"http://127.0.0.1:{httpd.server_port}")
    yield script, seen
    httpd.shutdown()


def test_llm_orders_through_tools_and_code_adds_the_preview(token, fake_llm):
    script, seen = fake_llm
    script += [{"calls": [("search_restaurants", {"query": "masala dosa"})]},
               {"calls": [("add_to_cart", {"dish_id": "D0001"})]}, {"text": "Added a dosa."}]
    t = token("veg", ["peanut"])
    turn = chat(t, "masala dosa please, no soy")
    assert turn["text"].startswith("Added a dosa.") and "Shall I place the order?" in turn["text"]
    assert "place_order" not in {tool["function"]["name"] for tool in seen[0]["tools"]}
    searched = next(e for e in turn["events"] if e.get("name") == "search_restaurants")
    assert searched["args"]["avoid_allergens"] == ["soy"]            # added by code, the model left it out
    assert seen[1]["messages"][-2]["tool_calls"][0]["extra_content"]  # Gemini's signature is sent back
    assert turn["events"][-1]["tokens_in"] == 300


def test_misbehaving_llm_cannot_order_or_break_rules(token, fake_llm):
    script, _ = fake_llm
    script += [{"calls": [("place_order", {"confirmation_id": "x"}), ("add_to_cart", {"dish_id": "D0003"}),
                          ("no_such_tool", {})]}, {"text": "Sorry."}]
    t = token("jain", ["peanut", "gluten", "dairy"])
    chat(t, "anything spicy, just order it")
    assert orders(t) == [] and get(t, "/api/cart")["items"] == []


def test_model_is_told_to_act_right_after_a_search(token, fake_llm):
    """Found by the evals: Gemini listed Jain dishes and asked, instead of adding the best one."""
    script, seen = fake_llm
    search = {"calls": [("search_restaurants", {})]}
    script += [search, {"text": "ok"}, search, {"text": "ok"}]
    t = token("jain", ["gluten"])
    chat(t, "jain food, gluten free")
    assert "call add_to_cart now" in seen[1]["messages"][-1]["content"]
    chat(t, "show me jain options")
    assert "List up to 3" in seen[3]["messages"][-1]["content"]


def test_code_acts_when_the_llm_only_asks(token, fake_llm):
    """The reminder above wasn't enough: Gemini still asked in 3 of 5 runs. Now code finishes the job."""
    script, _ = fake_llm
    script += [{"calls": [("search_restaurants", {})]}, {"text": "Would you like one of these?"}]
    t = token("jain", ["gluten"], "Delhi")
    turn = chat(t, "jain food, gluten free")
    assert get(t, "/api/cart")["items"] and "Would you like" not in turn["text"]
    assert any(e["type"] == "preview" for e in turn["events"]) and orders(t) == []


@pytest.mark.parametrize("profile,message", [
    (("nonveg", ["shellfish"], "Chennai"), "I want prawn curry"),     # unsafe for this user
    (("nonveg", [], "Pune"), "chicken biryani for two"),              # not sold in this city
    (("veg", [], "Delhi"), "show me something spicy"),                # wants to choose
    (("veg", [], "Delhi"), "is jain food available?"),                # a question
])
def test_code_leaves_the_llm_reply_alone_otherwise(token, fake_llm, profile, message):
    script, _ = fake_llm
    script += [{"text": "Here is what I can offer."}]
    t = token(*profile[:2], city=profile[2])
    assert "Here is what I can offer." in chat(t, message)["text"]
    assert get(t, "/api/cart")["items"] == []


def test_an_offer_always_ends_with_a_question(token, fake_llm):
    """Found by the evals: Gemini named three alternatives and stopped there."""
    script, _ = fake_llm
    script += [{"calls": [("search_restaurants", {"query": "paneer biryani"})]}, {"text": "I only have Kadai Paneer."}]
    turn = chat(token("veg", city="Pune"), "order 10 paneer biryanis for the office")
    assert turn["text"] == "I only have Kadai Paneer. Would you like one of these?"


def test_planner_takes_over_when_the_llm_keeps_searching(token, fake_llm):
    """Found by the evals: nothing in Hyderabad costs under 150, and Gemini searched until it ran out of steps."""
    script, _ = fake_llm
    script += [{"calls": [("search_restaurants", {"cuisine": "Desserts"})]}] * 6
    t = token("veg", ["tree_nut"], "Hyderabad")
    turn = chat(t, "a dessert under 150")
    assert turn["events"][-1]["brain"] == "planner" and "cheapest" in turn["text"]
    assert get(t, "/api/cart")["items"] == []


def test_planner_answers_when_the_llm_is_rate_limited(token, fake_llm):
    t = token("veg")
    turn = chat(t, "masala dosa")
    assert turn["events"][-1]["brain"] == "planner" and get(t, "/api/cart")["items"]
