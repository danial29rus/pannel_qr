"""Atomic PostgreSQL login budgets, shared by all API workers and restarts."""
import logging
import time

from fastapi import HTTPException
from sqlalchemy import case, delete, func, text
from sqlalchemy.dialects.postgresql import insert
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core.config import get_settings
from app.db.models import LoginRateLimit
from app.db.session import SessionLocal
from app.core.request_timing import request_started_at

logger = logging.getLogger(__name__)


async def check_login_budget(client_ip: str) -> None:
    settings = get_settings()
    current_window = func.now()
    same_window = LoginRateLimit.window_start > current_window - text("interval '1 minute'")
    rejected = False
    async with SessionLocal() as session:
        async with session.begin():
            for key, limit in (
                (f"ip:{client_ip}", settings.login_attempts_per_minute),
                ("global", settings.login_global_attempts_per_minute),
            ):
                statement = insert(LoginRateLimit).values(bucket_key=key, window_start=current_window, attempts=1)
                statement = statement.on_conflict_do_update(
                    index_elements=[LoginRateLimit.bucket_key],
                    set_={
                        "window_start": case((same_window, LoginRateLimit.window_start), else_=current_window),
                        "attempts": case(
                            (same_window, func.least(LoginRateLimit.attempts + 1, limit + 1)),
                            else_=1,
                        ),
                    },
                ).returning(LoginRateLimit.attempts)
                if (await session.scalar(statement)) > limit:
                    rejected = True
                    break
        # Prune in a separate transaction: never hold a global budget row lock
        # while deleting expired IP rows another worker may be refreshing.
        async with session.begin():
            await session.execute(delete(LoginRateLimit).where(LoginRateLimit.window_start < func.now() - text("interval '10 minutes'")))
    if rejected:
        raise HTTPException(429, "Too many login attempts. Try again in one minute.", headers={"Retry-After": "60"})


class LoginRateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.method == "POST" and request.url.path.rstrip("/") == f"{get_settings().api_prefix}/auth/login":
            try:
                # Uvicorn must receive forwarded addresses only from the trusted edge.
                # Never read X-Forwarded-For directly from an incoming request here.
                await check_login_budget(request.client.host if request.client else "unknown")
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            except Exception:
                logger.exception("Login rate-limit storage unavailable")
                return JSONResponse({"detail": "Login is temporarily unavailable"}, status_code=503)
        timing_token = request_started_at.set(time.perf_counter())
        try:
            response = await call_next(request)
        finally:
            request_started_at.reset(timing_token)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response
