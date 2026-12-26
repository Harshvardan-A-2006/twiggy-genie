"""Genie's hands: a real MCP client connected to this server's /mcp with the user's own token.

Everything the user said about safety is attached to the calls here, in code, so a model that forgets to pass
"no peanuts" cannot cause a mistake.
"""
import json
import re
import time

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from ..config import MCP_URL

WANTS_TO_CHOOSE = re.compile(r"\b(show|list|options|which|what|suggest|recommend|compare|dikhao|batao)\b")
# The model never sees place_order. Only a "yes" from the user, recognised in code, can trigger it.
HIDDEN_FROM_MODEL = {"place_order"}


class ToolFailed(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.code = message.split(":", 1)[0]


class Toolbox:
    def __init__(self, client: Client, state: dict):
        self.client, self.state = client, state
        self.calls = 0
        self.cart_changed = False
        self.preview: dict | None = None
        self.cart: dict = {}
        self.events: list[dict] = []   # shown in the chat as the tool trace
        # Limits the user stated in this conversation, set by genie.py for each turn.
        self.avoid: list[str] = []
        self.diet: str | None = None
        self.max_total: int | None = None

    async def specs(self) -> list[dict]:
        """The server's own tool list, in the format LLM APIs expect."""
        listed = await self.client.list_tools()
        return [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                  "parameters": t.input_schema}}
                for t in listed.tools if t.name not in HIDDEN_FROM_MODEL]

    def _with_limits(self, name: str, args: dict) -> dict:
        args = {k: v for k, v in args.items() if v is not None}
        if name in ("search_restaurants", "get_menu", "add_to_cart"):
            args["avoid_allergens"] = sorted({*(args.get("avoid_allergens") or []), *self.avoid})
            if self.diet:
                args["diet"] = self.diet
        if self.max_total is not None:
            if name in ("search_restaurants", "get_menu"):
                args["max_price"] = min(args.get("max_price", self.max_total), self.max_total)
            elif name == "add_to_cart":
                args["max_total"] = min(args.get("max_total", self.max_total), self.max_total)
        return {k: v for k, v in args.items() if v != []}

    async def call(self, name: str, **args) -> dict:
        args = self._with_limits(name, args)
        self.calls += 1
        number, started = self.calls, time.perf_counter()
        self.events.append({"type": "tool_call", "n": number, "name": name, "args": args})
        result = await self.client.call_tool(name, args)
        ms = round((time.perf_counter() - started) * 1000)
        if result.is_error:
            message = " ".join(c.text for c in result.content if c.type == "text")
            message = message.removeprefix(f"Error executing tool {name}: ")
            self.events.append({"type": "tool_result", "n": number, "ok": False, "ms": ms, "summary": message})
            raise ToolFailed(message)
        data = result.structured_content
        self._remember(name, data)
        self.events.append({"type": "tool_result", "n": number, "ok": True, "ms": ms,
                            "summary": summarise(name, data)})
        if name in ("add_to_cart", "view_cart"):
            self.events.append({"type": "cart", "cart": data})
        if name == "cancel_order":
            self.events.append({"type": "order_status", "order": data})
        return data

    def _remember(self, name: str, data: dict) -> None:
        if name == "add_to_cart":
            self.cart, self.cart_changed, self.preview = data, True, None
            self.state["pending"] = None      # the old preview no longer matches the cart
        elif name == "view_cart":
            self.cart = data
        elif name == "preview_order":
            self.preview, self.cart = data, data["cart"]
        elif name == "search_restaurants":
            self.state["options"] = [option(d, r) for r in data["restaurants"] for d in r["top_dishes"][:2]][:6]
        elif name == "get_menu":
            allowed = [d for d in data["dishes"] if d["allowed"]]
            self.state["options"] = [option(d, data["restaurant"]) for d in allowed[:6]]

    def drain(self) -> list[dict]:
        events, self.events = self.events, []
        return events


def option(d: dict, r: dict) -> dict:
    return {"dish_id": d["dish_id"], "name": d["name"], "price": d["price"], "spice": d["spice_level"],
            "eta": d["eta_minutes"], "restaurant_id": r["restaurant_id"], "restaurant": r["name"]}


def summarise(name: str, data: dict) -> str:
    """One readable line for the tool trace."""
    if name == "search_restaurants":
        hidden = sum(h["count"] for h in data["hidden_for_safety"])
        return f"{data['total_restaurants']} restaurants" + (f", {hidden} unsafe dishes hidden" if hidden else "")
    if name == "get_menu":
        allowed = sum(d["allowed"] for d in data["dishes"])
        return f"{allowed} of {len(data['dishes'])} dishes suit you at {data['restaurant']['name']}"
    if name in ("add_to_cart", "view_cart"):
        return f"{sum(i['quantity'] for i in data['items'])} items, ₹{data['total']}"
    if name == "preview_order":
        return f"₹{data['cart']['total']}, waiting for your yes"
    return f"{data['order_id']} is {data['status']}"


def for_model(data: dict) -> str:
    """Drop fields the model doesn't need: fewer tokens, faster answers."""
    keep_out = {"open_hours", "price_band", "description", "travel_minutes", "distance_km", "expires_in_seconds",
                "prep_minutes", "confirmation_id", "city", "allowed", "jain_friendly"}

    def trim(value):
        if isinstance(value, dict):
            if value.get("allowed") is False:
                return {"name": value["name"], "blocked": value["blocked_reason"]}
            return {k: trim(v) for k, v in value.items() if k not in keep_out and v not in (None, [], "")}
        if isinstance(value, list):
            return [trim(v) for v in value[:15]]
        return value
    return json.dumps(trim(data), ensure_ascii=False)


def next_step(name: str, data: dict, user_text: str) -> str:
    """A short instruction placed next to the search result, where the model reads it last.

    The rule is also in the system prompt, but the evals showed the model listing options instead of acting.
    """
    if name != "search_restaurants":
        return ""
    if not data["restaurants"]:
        return "NEXT: search at most once more, with fewer filters. If that is empty too, reply without searching."
    if not data["exact_match"] or data["hidden_for_safety"] and data["total_restaurants"] == 0:
        return "NEXT: say it isn't available and offer up to 3 of these. Add nothing."
    if WANTS_TO_CHOOSE.search(user_text.lower()):
        return "NEXT: the user wants to choose. List up to 3 options."
    return ("NEXT: if this is what the user asked for, call add_to_cart now with the best match, and don't ask which "
            "one. If it is only a substitute for something unavailable, offer it instead and add nothing.")


def connect(token: str) -> tuple[httpx2.AsyncClient, Client]:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30, trust_env=False)
    return http, Client(streamable_http_client(MCP_URL, http_client=http))
