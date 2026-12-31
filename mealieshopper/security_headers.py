"""Headers die de browser voorzichtiger maken, op elk antwoord van de app.

- `X-Content-Type-Options: nosniff`: de browser gaat uit van het type dat de app opgeeft.
- `Referrer-Policy: same-origin`: een andere site ziet het adres van de app niet.
- `Content-Security-Policy: frame-ancestors ...`: wie de app in een frame mag tonen, alleen met `MEALIESHOPPER_FRAME_ANCESTORS`.

Zonder die variabele mag elke pagina de app in een frame tonen, zoals altijd. Een webpagina-kaart of -paneel van Home Assistant heeft
een ander adres dan de app, en dat adres kent de app niet. "Alleen het eigen netwerk" is in een CSP niet uit te drukken: een
jokerteken mag alleen vooraan in een domeinnaam (`*.local`), niet in een IP-adres, en een bereik zoals 192.168.0.0/16 kent CSP niet.

Een antwoord dat zelf een van deze headers zet (het toestemmingsscherm van OAuth), houdt zijn eigen waarde.
"""

from __future__ import annotations

import logging
import re
from os import environ

from quart import Quart, Response, request

log: logging.Logger = logging.getLogger(__name__)

FRAME_VARIABLE: str = "MEALIESHOPPER_FRAME_ANCESTORS"
AH_PROXY_ENDPOINT: str = "ah_auth_proxy"
_KEYWORDS: frozenset[str] = frozenset({"self", "none"})
# Een host-source of scheme-source uit CSP: geen puntkomma, komma of spatie, want die beginnen een nieuwe regel of waarde.
_SOURCE: re.Pattern[str] = re.compile(r"(?:https?:|(?:https?://)?(?:\*|(?:\*\.)?[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::(?:\d{1,5}|\*))?/?)")


def frame_ancestors(value: str) -> str:
    """De CSP-regel voor `value` (adressen met spaties ertussen, `self` of `none`), of niets als `value` leeg is.

    Een adres dat geen geldige vorm heeft, telt niet mee. Blijft er dan niets over, dan mag alleen de app zelf het."""
    wanted: list[str] = value.replace(",", " ").split()
    if not wanted:
        return ""
    sources: list[str] = []
    for item in wanted:
        word: str = item.strip("'\"").lower()
        if word in _KEYWORDS:
            sources.append(f"'{word}'")
        elif _SOURCE.fullmatch(item):
            sources.append(item)
        else:
            log.warning("%s: %r is geen geldig adres en telt niet mee", FRAME_VARIABLE, item)
    if len(sources) > 1:  # 'none' geldt alleen als het er alleen staat
        sources = [source for source in sources if source != "'none'"]
    return f"frame-ancestors {' '.join(dict.fromkeys(sources)) or chr(39) + 'self' + chr(39)}"


def register(app: Quart) -> None:
    policy: str = frame_ancestors(environ.get(FRAME_VARIABLE, ""))

    @app.after_request
    async def _security_headers(response: Response) -> Response:
        if request.endpoint == AH_PROXY_ENDPOINT:
            # Pagina's en scripts van AH: hun type en Referer blijven zoals AH ze bedoelt, anders kan het inloggen breken. Deze
            # pagina opent altijd in een eigen tabblad, dus een andere site hoeft haar niet in een frame te tonen.
            response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
            return response
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if policy:
            response.headers.setdefault("Content-Security-Policy", policy)
        return response
