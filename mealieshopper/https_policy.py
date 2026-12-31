"""Alleen https (`MEALIESHOPPER_REQUIRE_HTTPS`), standaard uit.

Veel installaties draaien op http in het eigen netwerk, en dat blijft werken: daar toont de pagina alleen een korte melding
(static/app.js). Wie een reverse proxy met https heeft, zet de variabele aan. Dan geldt:

- een verzoek over http krijgt een weigering met uitleg, voor de pagina's, `/api`, OAuth en MCP. Alleen `/healthz` en de
  statische bestanden blijven open, en een verzoek vanaf de machine zelf (loopback) gaat altijd door;
- de sessiecookie krijgt altijd het kenmerk Secure (`auth.set_session_cookie`);
- een antwoord over https krijgt HSTS, alleen voor deze hostnaam.

Of een verzoek https is, zegt `auth.request_is_secure`.
"""

from __future__ import annotations

import ipaddress
import os

from quart import Quart, Response, jsonify, make_response, request

from .i18n import tr

# Dertig dagen: lang genoeg voor wie de app gebruikt, en wie terug wil naar http wacht geen jaar op zijn browser. Zonder
# includeSubDomains en preload: andere diensten op hetzelfde domein vallen er niet onder.
HSTS: str = "max-age=2592000"
OPEN_PATHS: frozenset[str] = frozenset({"/healthz", "/favicon.ico"})
OPEN_PREFIXES: tuple[str, ...] = ("/static/",)
# De rest van de adressen is een pagina, en die krijgt de uitleg als pagina in plaats van JSON.
DATA_PREFIXES: tuple[str, ...] = ("/api/", "/oauth/", "/.well-known/", "/mcp")


def required() -> bool:
    """Of deze installatie alleen https toelaat. Per aanroep gelezen, zoals de andere instellingen uit de omgeving."""
    return os.environ.get("MEALIESHOPPER_REQUIRE_HTTPS", "").strip().lower() in {"1", "true", "yes", "on"}


def loopback(host: str) -> bool:
    """`localhost` of een loopback-adres, met of zonder blokhaken."""
    name: str = host.strip().strip("[]").rstrip(".").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _host_name() -> str:
    host: str = request.host or ""
    return host[: host.find("]") + 1] if host.startswith("[") else host.partition(":")[0]


def _from_this_machine() -> bool:
    """De client en het gevraagde adres zijn allebei loopback. Een proxy op dezelfde machine die het adres
    van de bezoeker of de publieke naam doorgeeft, telt dus niet mee. Via een doorgezette poort van Docker komt een verzoek niet
    van loopback, ook niet als je op de host `localhost` opent."""
    return loopback(request.remote_addr or "") and loopback(_host_name())


def refused() -> bool:
    """Of dit verzoek over http binnenkomt terwijl alleen https mag."""
    from . import auth  # late import: auth gebruikt deze module

    path: str = request.path
    if not required() or path in OPEN_PATHS or path.startswith(OPEN_PREFIXES):
        return False
    return not auth.request_is_secure() and not _from_this_machine()


MESSAGE: tuple[str, str] = (
    "Deze MealieShopper werkt alleen via https://. Open het https-adres. Gebruik je dat al, laat de reverse proxy dan de header "
    "X-Forwarded-Proto: https meesturen.",
    "This MealieShopper only works over https://. Open the https address. If you already do, have the reverse proxy send the header "
    "X-Forwarded-Proto: https.",
)


def register(app: Quart) -> None:
    """Hoort voor elke andere `before_request` die iets opzoekt of bewaart."""

    @app.before_request
    async def require_https() -> Response | None:
        if not refused():
            return None
        if request.path.startswith(DATA_PREFIXES):
            answer: Response = jsonify({"error": tr(*MESSAGE), "code": "https_required"})
        else:
            # In beide talen: de taalkeuze staat in een cookie die over https gezet is, en die komt over http niet mee.
            answer = await make_response(
                "<!doctype html><html lang=nl><meta charset=utf-8><meta name=viewport content='width=device-width'><title>MealieShopper</title>"
                "<body style='font:1.1rem/1.5 sans-serif;max-width:36rem;margin:3rem auto;padding:0 1rem'>"
                f"<p>{MESSAGE[0]}</p><p lang=en>{MESSAGE[1]}</p>"
            )
        answer.status_code = 403
        answer.headers["Cache-Control"] = "no-store"
        return answer

    @app.after_request
    async def strict_transport(response: Response) -> Response:
        from . import auth

        if required() and auth.request_is_secure() and not loopback(_host_name()):
            response.headers.setdefault("Strict-Transport-Security", HSTS)
        return response
