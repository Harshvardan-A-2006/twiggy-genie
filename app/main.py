"""One web service: REST API, MCP server, Genie and the web app."""
import asyncio
import contextlib
import logging

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import catalog, commerce
from .api import router
from .config import WEB_DIR
from .db import Base, engine
from .errors import TwiggyError
from .mcp_server import McpAuthMiddleware, mcp, mcp_app

log = logging.getLogger("twiggy")


async def simulator() -> None:
    """Drives orders PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED."""
    while True:
        try:
            await asyncio.to_thread(commerce.advance_all)
        except Exception:  # a database hiccup must not stop the simulator for good
            log.exception("simulator tick failed")
        await asyncio.sleep(1)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(engine)
    catalog.seed_and_load()
    task = asyncio.create_task(simulator())
    async with mcp.session_manager.run():
        yield
    task.cancel()


app = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan)
app.add_middleware(McpAuthMiddleware)
# Browser-based MCP clients (Inspector) call from other origins. Cookies are not allowed across origins.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                   expose_headers=["Mcp-Session-Id", "WWW-Authenticate"])


@app.exception_handler(TwiggyError)
async def twiggy_error(_: Request, e: TwiggyError) -> JSONResponse:
    return JSONResponse({"error": e.code, "message": e.message, **e.details}, status_code=e.status)


@app.get("/health")
def health() -> dict:
    return {"ok": True, "restaurants": len(catalog.RESTAURANTS), "dishes": len(catalog.DISHES)}


app.include_router(router)
app.router.routes.extend(mcp_app.routes)
app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
