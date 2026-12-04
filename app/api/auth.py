"""API key and HTMX CSRF authentication dependencies."""

from __future__ import annotations

import hmac
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Request, status


async def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """Validate X-API-Key header using constant-time comparison."""
    expected: str = request.app.state.settings.app_api_key
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key",
        )


async def verify_ui_csrf(
    request: Request,
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> None:
    """Validate per-boot X-CSRF-Token and loopback Origin/Referer for /ui/* mutations."""
    expected_token: str = request.app.state.ui_csrf_token
    if not x_csrf_token or not hmac.compare_digest(x_csrf_token, expected_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing X-CSRF-Token",
        )

    origin = request.headers.get("origin") or request.headers.get("referer")
    if origin:
        parsed = urlsplit(origin)
        host = (parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Disallowed UI origin",
            )
