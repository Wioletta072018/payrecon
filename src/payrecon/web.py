from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, sessionmaker

from .auth import FailureLimiter, Verifier
from .money import format_amount

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["money"] = lambda cents, currency="UAH": format_amount(cents, currency)
basic = HTTPBasic(auto_error=False)
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def get_session(request: Request) -> Iterator[Session]:
    factory: sessionmaker[Session] = request.app.state.session_factory
    with factory() as session:
        yield session


def current_user(
    request: Request, credentials: Annotated[HTTPBasicCredentials | None, Depends(basic)]
) -> str:
    users = request.app.state.settings.users
    if not users:
        return "anonymous"
    limiter: FailureLimiter = request.app.state.limiter
    address = request.client.host if request.client else "unknown"
    if limiter.blocked(address):
        raise HTTPException(status_code=429, detail="too many failed sign-ins, try later")
    if credentials is not None:
        stored = users.get(credentials.username)
        verifier: Verifier = request.app.state.verifier
        if verifier.check(
            credentials.password, stored.get_secret_value() if stored is not None else None
        ):
            return credentials.username
        limiter.failed(address)
    raise HTTPException(
        status_code=401,
        detail="authentication required",
        headers={"WWW-Authenticate": 'Basic realm="payrecon"'},
    )


def same_origin(request: Request) -> None:
    """Browsers always send Origin with a POST; scripts and curl do not and cannot be
    tricked into a cross-site request."""
    origin = request.headers.get("origin")
    if origin is None:
        return
    if origin == "null" or urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(status_code=403, detail="cross-site request")


SessionDep = Annotated[Session, Depends(get_session)]
UserDep = Annotated[str, Depends(current_user)]
Guarded = [Depends(same_origin)]
