from contextvars import ContextVar

# Server-owned clock: never accept timing supplied by a merchant or provider.
request_started_at: ContextVar[float | None] = ContextVar("request_started_at", default=None)
