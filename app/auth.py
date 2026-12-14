"""Authentication for the staff console and the trusted rider gateway."""

from secrets import compare_digest

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBasic, HTTPBasicCredentials, HTTPBearer

from app.config import settings

staff_credentials = HTTPBasic(auto_error=False)
gateway_credentials = HTTPBearer(auto_error=False)


def require_staff(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(staff_credentials),
):
    if not settings.DEMO_MODE:
        if not settings.OPS_PASSWORD:
            raise HTTPException(503, "Staff access is not configured")
        if (
            credentials is None
            or not compare_digest(credentials.username.encode(), settings.OPS_USERNAME.encode())
            or not compare_digest(credentials.password.encode(), settings.OPS_PASSWORD.encode())
        ):
            raise HTTPException(401, "Staff sign-in required", headers={"WWW-Authenticate": "Basic"})
    if request.method not in ("GET", "HEAD") and (
        request.headers.get("sec-fetch-site") == "cross-site"
        or (
            (origin := request.headers.get("origin"))
            and origin != (settings.OPS_ORIGIN or str(request.base_url).rstrip("/"))
        )
    ):
        raise HTTPException(403, "Cross-origin staff action denied")


def require_gateway(
    credentials: HTTPAuthorizationCredentials | None = Depends(gateway_credentials),
):
    if not settings.GATEWAY_TOKEN:
        raise HTTPException(503, "Rider gateway is not configured")
    if credentials is None or not compare_digest(
        credentials.credentials.encode(), settings.GATEWAY_TOKEN.encode()
    ):
        raise HTTPException(401, "Trusted rider gateway required", headers={"WWW-Authenticate": "Bearer"})


def require_message_access(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(gateway_credentials),
):
    if settings.DEMO_MODE:
        if request.headers.get("sec-fetch-site") == "cross-site":
            raise HTTPException(403, "Cross-origin demo message denied")
    else:
        require_gateway(credentials)
