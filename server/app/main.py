import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .config import get_settings
from .crypto import CryptoError, TokenCipher
from .db import REQUEUE_EXPIRED_LEASES, Database
from .errors import (
    ProblemException,
    problem_exception_handler,
    unhandled_exception_handler,
)
from .gateway import build_gateway
from .storage import build_store
from .workers import Janitor, Publisher, TokenRefresher

log = logging.getLogger("starling")

LEASE_REAPER_INTERVAL_SECONDS = 30


async def _lease_reaper(db: Database) -> None:
    """Returns tasks whose device died mid-run to the queue.

    Without this a crashed client would strand its leases until manual
    intervention, since nothing else clears ``state = 'leased'``.
    """
    while True:
        try:
            await asyncio.sleep(LEASE_REAPER_INTERVAL_SECONDS)
            rows = await db.fetch(REQUEUE_EXPIRED_LEASES)
            if rows:
                log.info("requeued %d expired lease(s)", len(rows))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("lease reaper iteration failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    )

    db = Database(settings)
    await db.connect()

    if not await db.healthy():
        await db.disconnect()
        raise RuntimeError("database unreachable at startup")

    app.state.settings = settings
    app.state.db = db

    background = [asyncio.create_task(_lease_reaper(db), name="lease-reaper")]

    # The social stack is optional: without a KEK the server still runs the
    # device fleet, it just cannot decrypt tokens, so publishing stays off
    # rather than failing every request at runtime.
    app.state.http = httpx.AsyncClient(timeout=30.0)
    app.state.cipher = None
    app.state.gateway = None
    app.state.store = build_store(settings)
    log.info("object storage backend: %s", settings.storage_backend)

    if settings.token_kek:
        try:
            app.state.cipher = TokenCipher.from_env()
            app.state.gateway = build_gateway(
                settings.social_gateway_mock, app.state.http
            )
            if settings.publisher_enabled:
                publisher = Publisher(
                    db, app.state.gateway, app.state.cipher, app.state.store
                )
                background.append(
                    asyncio.create_task(publisher.run_forever(), name="publisher")
                )
            # Refreshing needs the real Graph API; in mock mode there is no
            # token to exchange, so running it would only log failures.
            if settings.meta_app_secret and not settings.social_gateway_mock:
                refresher = TokenRefresher(
                    db, app.state.cipher, app.state.http, settings
                )
                background.append(
                    asyncio.create_task(refresher.run_forever(), name="token-refresher")
                )
            log.info(
                "social gateway enabled (mock=%s)", settings.social_gateway_mock
            )
        except CryptoError:
            log.exception("token cipher unavailable; social features disabled")
    else:
        log.warning("TOKEN_KEK unset; social publishing and inbox reply disabled")

    # The janitor purges abandoned uploads and stale oauth states; it runs
    # regardless of the social stack since oauth states accrue either way.
    janitor = Janitor(db, app.state.store)
    background.append(asyncio.create_task(janitor.run_forever(), name="janitor"))

    log.info("starling api ready (environment=%s)", settings.environment)

    try:
        yield
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await app.state.http.aclose()
        await db.disconnect()


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="Starling Device Fleet Orchestration API",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None if settings.is_production else "/redoc",
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    if settings.cors_allow_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allow_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    app.add_exception_handler(ProblemException, problem_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    from .routes import api_v1

    app.include_router(api_v1)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        ok = await app.state.db.healthy()
        return JSONResponse(
            status_code=200 if ok else 503,
            content={"status": "ready" if ok else "degraded"},
        )

    return app


app = create_app()
