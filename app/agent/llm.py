"""Streaming tool calls against any OpenAI-compatible API (Gemini, Groq, OpenRouter)."""
import json
import os
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    api_key: str
    model: str
    usd_in: float   # list price per million tokens, used for the cost column in the evals
    usd_out: float


def providers() -> list[Provider]:
    """Configured providers in the order they are tried. If one is rate limited, the next one answers."""
    options = [
        ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.5-flash-lite", 0.30, 2.50),
        ("groq", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", 0.33, 0.71),
        ("openrouter", "https://openrouter.ai/api/v1", "", 0.0, 0.0),
    ]
    found = []
    for name, url, default_model, usd_in, usd_out in options:
        prefix = name.upper()
        key, model = os.getenv(f"{prefix}_API_KEY", ""), os.getenv(f"{prefix}_MODEL", "") or default_model
        if key and model:
            found.append(Provider(name, os.getenv(f"{prefix}_BASE_URL", url), key, model,
                                  float(os.getenv(f"{prefix}_USD_IN", usd_in)),
                                  float(os.getenv(f"{prefix}_USD_OUT", usd_out))))
    return found


class LLMError(Exception):
    pass


async def stream(provider: Provider, messages: list[dict], tools: list[dict]):
    """Yield ("text", chunk) while the model writes, then one ("done", {message, tokens_in, tokens_out})."""
    body = {"model": provider.model, "messages": messages, "tools": tools, "stream": True,
            "stream_options": {"include_usage": True}, "temperature": 0.2}
    text, calls, usage = "", {}, {}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=8)) as client:
            async with client.stream("POST", f"{provider.base_url}/chat/completions", json=body,
                                     headers={"Authorization": f"Bearer {provider.api_key}"}) as response:
                if response.status_code != 200:
                    detail = (await response.aread()).decode("utf-8", "replace")[:300]
                    raise LLMError(f"{provider.name} returned {response.status_code}: {detail}")
                async for line in response.aiter_lines():
                    if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                        continue
                    chunk = json.loads(line[5:])
                    usage = chunk.get("usage") or usage
                    if not chunk.get("choices"):
                        continue
                    delta = chunk["choices"][0].get("delta") or {}
                    if delta.get("content"):
                        text += delta["content"]
                        yield "text", delta["content"]
                    for part in delta.get("tool_calls") or []:
                        _merge_call(calls, part)
    except (httpx.HTTPError, json.JSONDecodeError) as e:
        raise LLMError(f"{provider.name}: {type(e).__name__}") from e

    message = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = list(calls.values())
    elif not text:
        raise LLMError(f"{provider.name} returned an empty answer")
    yield "done", {"message": message, "tokens_in": usage.get("prompt_tokens", 0),
                   "tokens_out": usage.get("completion_tokens", 0)}


def _merge_call(calls: dict, part: dict) -> None:
    """A tool call arrives in pieces: the name first, then the arguments a few characters at a time."""
    # Gemini may send several complete calls with the same index, each with its own id.
    key = part.get("index", 0)
    function = part.get("function") or {}
    if part.get("id") and key in calls and calls[key]["id"] != part["id"]:
        key = part["id"]
    elif calls and key not in calls and not part.get("id") and not function.get("name"):
        key = next(reversed(calls))  # more arguments for the latest call
    call = calls.setdefault(key, {"id": part.get("id") or f"call_{len(calls)}", "type": "function",
                                  "function": {"name": "", "arguments": ""}})
    call["function"]["name"] += function.get("name") or ""
    call["function"]["arguments"] += function.get("arguments") or ""
    if part.get("extra_content"):  # Gemini's thought signature must be sent back or the next call fails
        call["extra_content"] = part["extra_content"]
