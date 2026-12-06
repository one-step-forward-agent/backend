import asyncio
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import admin, admin_email, blog, completion, desktop, friends, integrations, internal, journeys, metrics, reassignments, reminders, shared_storage, teams
from app.api.auth import google_router, yandex_router, apple_router, notion_router, jira_router, obsidian_router,  session_router
from app.api.routes import router
from app.api import proactivity as proactivity_api
from app.core import errors, ratelimit
from app.core.config import settings
from app.core.database import engine
from app.core.make_admin import grant_listed
from app.models import models  # noqa: F401
from app.services.events import google_catch_up_loop
from app.services import product_metrics, usage
from app.services import proactivity, email_campaigns

settings.validate()

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Writes from one address per minute: far above what a person clicks, a cap for scripts flooding the API
WRITES_PER_IP_PER_MINUTE = 120


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings.storage_path.mkdir(parents=True, exist_ok=True)
    await grant_listed(settings.admin_emails)
    catch_up = asyncio.create_task(google_catch_up_loop()) if settings.google_client_id else None
    proactive = asyncio.create_task(proactivity.run_loop())
    email_worker = asyncio.create_task(email_campaigns.run_loop())
    yield
    email_worker.cancel()
    await asyncio.gather(email_worker, return_exceptions=True)
    proactive.cancel()
    await asyncio.gather(proactive, return_exceptions=True)
    if catch_up:
        catch_up.cancel()
    await engine.dispose()


docs = {} if settings.enable_docs else {"docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(title="Deyla API", version="0.1.0", lifespan=lifespan, **docs)
errors.install(app)


@app.middleware("http")
async def track_product_actions(request: Request, call_next):
    # A shared request-local container survives Starlette's middleware task boundary.
    actor = {"scope": request.scope}
    context = usage.request_actor.set(actor)
    user_context = usage.current_user_id.set(None)
    try:
        response = await call_next(request)
        endpoint = request.scope.get("endpoint")
        name = getattr(endpoint, "__name__", "")
        if 200 <= response.status_code < 300 and actor.get("user_id") and name in product_metrics.TARGET_ROUTES:
            await product_metrics.record_activity(actor["user_id"], name)
        return response
    finally:
        usage.request_actor.reset(context)
        usage.current_user_id.reset(user_context)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if settings.cookie_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _same_origin_or_allowed(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True
    origin = origin.rstrip("/")
    if origin in settings.cors_origins:
        return True
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    return urlsplit(origin).netloc == host


@app.middleware("http")
async def reject_cross_site_writes(request: Request, call_next):
    if request.method in UNSAFE_METHODS and not _same_origin_or_allowed(request):
        return JSONResponse({"detail": errors.SERVER_ERROR}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def throttle_writes(request: Request, call_next):
    # The bot's internal API comes from one address for all its users
    if request.method in UNSAFE_METHODS and not request.url.path.startswith("/internal/"):
        key = f"writes:{ratelimit.client_ip(request)}"
        if ratelimit.is_limited(key, WRITES_PER_IP_PER_MINUTE, 60):
            return JSONResponse({"detail": "Слишком много запросов, подождите минуту"}, status_code=429, headers={"Retry-After": "60"})
        ratelimit.record(key)
    return await call_next(request)


if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
        max_age=600,
    )


app.include_router(router)
app.include_router(proactivity_api.router)
app.include_router(desktop.router)
app.include_router(desktop.auth_router)
app.include_router(google_router)
app.include_router(yandex_router)
app.include_router(apple_router)
app.include_router(notion_router)
app.include_router(jira_router)
app.include_router(obsidian_router)
app.include_router(session_router)
app.include_router(integrations.router)
app.include_router(reminders.router)
app.include_router(friends.router)
app.include_router(teams.router)
app.include_router(shared_storage.router)
app.include_router(completion.router)
app.include_router(reassignments.router)
app.include_router(internal.router)
app.include_router(admin.router)
app.include_router(admin_email.router)
app.include_router(journeys.router)
app.include_router(metrics.router)
app.include_router(blog.router)
app.include_router(blog.admin_router)


@app.get("/health")
async def health():
    return {"status": "ok"}
