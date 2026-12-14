"""
Request-scoped context shared by the API and the logger.

Kept in its own dependency-free module so that importing the logger (which
every module does, including the terminal CLI) does not pull in FastAPI,
Starlette and Redis just to read one context variable.
"""

from __future__ import annotations

from contextvars import ContextVar

# The current request's correlation id; "no-request" outside an API request.
request_id_ctx: ContextVar[str] = ContextVar("request_id", default="no-request")
