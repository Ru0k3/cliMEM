import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .filter import get_chat_log
from .memory import ensure_cognee_connection
from .proxy import router
from .session import idle_watcher, save_current_session
from .storage import close_database, init_database


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Local mode: returns immediately.
    # Cloud mode: verifies the Cognee connection once at startup.
    await ensure_cognee_connection()
    try:  # Cognee is optional: proxy must start (fail-open) without it.
        import cognee

        await cognee.run_migrations()
    except Exception:
        pass
    init_database()

    watcher_task = asyncio.create_task(
        idle_watcher()
    )

    try:
        yield

    finally:
        # Stop the watcher and wait for it, so it cannot race the
        # shutdown save below.
        watcher_task.cancel()
        await asyncio.gather(watcher_task, return_exceptions=True)

        print("\nSaving session...\n")

        try:
            await save_current_session(
                "normal_shutdown"
            )
        finally:
            # The DB must close even if the final save fails.
            close_database()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
# DNS-rebinding guard: only loopback Host headers are served.
app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testclient", "testserver"]
)


@app.middleware("http")
async def _require_json(request: Request, call_next):
    # Drive-by websites can only send CORS "simple" requests (text/plain);
    # real agents send application/json. Rejecting non-JSON POSTs stops a
    # visited page from spending the provider key or poisoning memory.
    if request.method == "POST" and request.url.path.startswith("/v1/"):
        ctype = request.headers.get("content-type", "").split(";")[0].strip()
        if ctype != "application/json":
            return JSONResponse(
                status_code=415,
                content={"error": {"message": "content-type must be application/json",
                                   "type": "invalid_request_error"}},
            )
    return await call_next(request)

app.include_router(router)


@app.get("/")
async def health():
    return {"message": "server is alive"}


# The raw chat log is private conversation content. It is only ever
# needed locally (debugging/e2e), so refuse non-loopback callers even
# if uvicorn is bound to a public interface.
_LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}


@app.get("/chat-log")
async def chat_log(request: Request):
    client = request.client.host if request.client else None
    if client not in _LOOPBACK:
        raise HTTPException(status_code=403, detail="loopback only")
    return get_chat_log()
