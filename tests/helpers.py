import asyncio
import json

import httpx
import httpx2
from conftest import BASE
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


def mcp(token: str, *calls: tuple, mode="auto") -> list:
    """Run tool calls in one MCP connection. Arguments can be functions of the earlier results."""
    async def run():
        results = []
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False) as http:
            async with Client(streamable_http_client(BASE + "/mcp", http_client=http), mode=mode) as client:
                for name, args in calls:
                    results.append(await client.call_tool(name, args(results) if callable(args) else args))
        return results
    return asyncio.run(run())


def text(result) -> str:
    return result.content[0].text


def chat(token: str, message: str) -> dict:
    """One Genie turn: {'text', 'events'}."""
    events = []
    with httpx.stream("POST", BASE + "/api/chat", json={"message": message}, timeout=30,
                      headers={"Authorization": f"Bearer {token}"}) as response:
        assert response.status_code == 200
        events = [json.loads(line[5:]) for line in response.iter_lines() if line.startswith("data:")]
    return {"text": "".join(e["delta"] for e in events if e["type"] == "text"), "events": events}


def get(token: str, path: str):
    return httpx.get(BASE + path, headers={"Authorization": f"Bearer {token}"}).json()
