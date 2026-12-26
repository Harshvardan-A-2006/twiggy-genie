"""Starts the real server on a free port with an empty database. Tests talk to it over HTTP and MCP."""
import os
import socket
import tempfile
import threading
import time

with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    PORT = s.getsockname()[1]
os.environ.update(PORT=str(PORT), DATABASE_URL=os.getenv("TEST_DATABASE_URL") or
                  f"sqlite:///{tempfile.mkdtemp()}/test.db", MCP_URL=f"http://127.0.0.1:{PORT}/mcp")
for name in ("GEMINI", "GROQ", "OPENROUTER"):   # tests never call a real LLM
    os.environ[f"{name}_API_KEY"] = ""

import httpx
import pytest
import uvicorn

BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture(scope="session", autouse=True)
def server():
    from app.main import app
    instance = uvicorn.Server(uvicorn.Config(app, port=PORT, log_level="warning"))
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    while not instance.started:
        time.sleep(0.05)
    yield
    instance.should_exit = True
    thread.join(5)


@pytest.fixture
def token():
    def make(diet="nonveg", allergens=(), city="Bengaluru", **more) -> str:
        r = httpx.post(BASE + "/api/eval/token", json={"diet": diet, "allergens": list(allergens), "city": city, **more})
        assert r.status_code == 200, r.text
        return r.json()["token"]
    return make
