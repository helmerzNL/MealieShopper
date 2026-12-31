"""Het koppelen van Albert Heijn dat nu loopt, per browser.

De terugkeeradressen en de inlogproxy van AH doen alleen iets nadat de beheerder in dezelfde browser op "Inloggen bij Albert Heijn"
klikte. Die klik zet een cookie met een willekeurige waarde. De server onthoudt daarvan de hash, wie het was en tot wanneer. Een code
inwisselen verbruikt de poging. Een regel plakken in de app gaat hier niet langs: dat is zelf al een handeling in de app.

Alles staat in het geheugen: na een herstart begint de gebruiker opnieuw.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from quart import request

from . import auth, server_settings

COOKIE_NAME: str = "ms_ah_link"  # `ms_`: de inlogproxy stuurt hem niet naar AH
COOKIE_PATH: str = "/api/ah/auth"
MAX_AGE_SECONDS: int = 15 * 60
MAX_PENDING: int = 50

_pending: dict[str, tuple[str, float]] = {}  # hash van de cookie -> (gebruiker, verloopt op)


def _key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


async def _from_the_app() -> bool:
    """Of de klik uit de app zelf kwam (of uit de adresbalk). Over http op het eigen netwerk stuurt een browser geen
    `Sec-Fetch-Site`; dan telt de `Referer`."""
    site: str = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if site:
        return site in {"same-origin", "none"}
    try:
        referer: str = urlsplit(request.headers.get("Referer", "")).netloc.lower()
        own: set[str] = {request.host.lower(), urlsplit(await server_settings.public_base_url()).netloc.lower()}
    except ValueError:
        return False
    return bool(referer) and referer in own


async def start(response: Any) -> None:
    """Begin een poging en zet de cookie op `response`. Kwam het verzoek niet uit de app, dan gebeurt er niets."""
    if not await _from_the_app():
        return
    now: float = time.time()
    for key in [key for key, (_user, expires) in _pending.items() if expires <= now]:
        del _pending[key]
    while len(_pending) >= MAX_PENDING:
        del _pending[next(iter(_pending))]
    value: str = secrets.token_urlsafe(32)
    _pending[_key(value)] = (await auth.acting_user_id(), now + MAX_AGE_SECONDS)
    response.set_cookie(COOKIE_NAME, value, max_age=MAX_AGE_SECONDS, httponly=True, secure=auth.request_is_secure(), samesite="Lax", path=COOKIE_PATH)


async def active() -> bool:
    """Of deze browser en deze gebruiker een poging hebben lopen."""
    found: tuple[str, float] | None = _pending.get(_key(request.cookies.get(COOKIE_NAME, "")))
    return found is not None and found[1] > time.time() and found[0] == await auth.acting_user_id()


async def consume() -> bool:
    """`active`, en de poging is daarna op."""
    user: str = await auth.acting_user_id()  # voor het lezen: tussen `get` en `pop` zit geen `await`
    key: str = _key(request.cookies.get(COOKIE_NAME, ""))
    found: tuple[str, float] | None = _pending.get(key)
    if found is None or found[0] != user:
        return False
    del _pending[key]
    return found[1] > time.time()
