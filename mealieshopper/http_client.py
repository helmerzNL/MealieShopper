"""Uitgaande http-verzoeken: een gedeelde `httpx.AsyncClient` per naam en per event loop.

Elke module die met een winkel, Mealie of GitHub praat, haalt haar client hier op met `client("naam")`. Zo
gelden overal dezelfde regels:

* een vaste User-Agent (`DEFAULT_USER_AGENT`) als de aanroeper zelf geen meegeeft, nooit die van httpx,
* geen cookies: een cookie uit een antwoord gaat nooit mee met een later verzoek,
* de omgeving telt mee zoals bij requests in 3.x: HTTP(S)_PROXY, ALL_PROXY, NO_PROXY, SSL_CERT_FILE en
  SSL_CERT_DIR (`trust_env=True`), en REQUESTS_CA_BUNDLE of anders CURL_CA_BUNDLE als eigen CA-bestand of -map,
* de hooks van het auditlog (`audit.httpx_hooks()`).

Drie verschillen met requests in 3.x blijven bewust staan:

* NO_PROXY met een IP-bereik (`192.168.0.0/16`) telt bij httpx niet. Zet er hostnamen of losse IP-adressen in.
* `.netrc` wordt niet meer gelezen: httpx kent dat alleen als eigen `auth`, en die geven we niet mee.
* SSL_CERT_FILE en SSL_CERT_DIR gelden als REQUESTS_CA_BUNDLE en CURL_CA_BUNDLE leeg zijn. requests negeerde ze.

Een `httpx.AsyncClient` hoort bij de event loop waarin hij zijn verbindingen opent. Daarom bewaren we de
clients per loop: een nieuwe loop (een test, `asyncio.run`) krijgt nieuwe clients. Een loop verdwijnt niet
vanzelf uit `_clients`: een client die een verzoek deed, houdt open verbindingen vast, en die houden de loop
vast. De regel voor een loop leeft dus zolang zijn clients open zijn. Productie heeft een loop en sluit de
clients bij het afsluiten. Elke losse `asyncio.run(...)` die een client gebruikte, eindigt daarom met
`await aclose_all()`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import ssl
import sys
import weakref
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from os import environ
from pathlib import Path
from typing import Any

import httpcore
import httpx
from authlib.integrations.httpx_client import AsyncOAuth2Client

from . import audit, urls

# httpcore vraagt bij elk slot en elke verbinding `import sniffio` (`httpcore._synchronization.current_async_library`), en valt
# zonder sniffio terug op asyncio. Die import faalt dan elke keer opnieuw, en een mislukte import zoekt heel sys.path af, met
# een stat per map. Op de event loop laat elke stat de GIL los, en terwijl een andere thread rekent krijgt de loop hem pas na
# het wisselinterval terug: onder belasting een stilstand van 108 tot 145 ms (taak 9c). None in sys.modules laat de import
# meteen falen, zonder te zoeken (de taalreferentie, "The module cache"). Alleen als sniffio er echt niet is.
if "sniffio" not in sys.modules and importlib.util.find_spec("sniffio") is None:
    sys.modules["sniffio"] = None  # type: ignore[assignment]

logger: logging.Logger = logging.getLogger(__name__)

# Chrome 157 op Android, stabiel sinds 2026-11-03, opgezocht 2026-11-06
DEFAULT_USER_AGENT: str = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Mobile Safari/537.36"

_clients: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, httpx.AsyncClient]] = weakref.WeakKeyDictionary()


def _headers(headers: dict[str, str] | None) -> httpx.Headers:
    """`DEFAULT_USER_AGENT`, met `headers` eroverheen (een eigen `User-Agent` wint).

    Een lege `User-Agent` of die van httpx zelf (`python-httpx/...`) geeft een ValueError: elke bron heeft een eigen of de
    standaard, nooit die van de bibliotheek."""
    wanted: httpx.Headers = httpx.Headers({"User-Agent": DEFAULT_USER_AGENT})
    wanted.update(headers or {})
    agent: str = wanted.get("User-Agent", "").strip()
    if not agent or agent.lower().startswith("python-httpx"):
        raise ValueError(f"http_client: een client zonder eigen User-Agent ({agent!r})")
    return wanted


def client(
    name: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float | httpx.Timeout = 30.0,
    follow_redirects: bool = True,
) -> httpx.AsyncClient:
    """De client `name` van de lopende event loop. Bestaat hij nog niet, dan maken we hem aan.

    Alleen aan te roepen binnen een lopende loop (dus vanuit een coroutine): daarbuiten geeft
    `asyncio.get_running_loop()` een RuntimeError. `headers` komen over de standaard heen, dus een eigen
    `User-Agent` wint. De instellingen van de eerste aanroep voor een naam gelden, latere aanroepen met andere
    instellingen krijgen zonder melding dezelfde client terug. Headers of een time-out voor een enkel verzoek
    geef je aan dat verzoek zelf mee.
    """
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    clients: dict[str, httpx.AsyncClient] = _clients.setdefault(loop, {})
    wanted: httpx.Headers = _headers(headers)
    existing: httpx.AsyncClient | None = clients.get(name)
    if existing is not None and not existing.is_closed:
        return existing
    made: httpx.AsyncClient = _new_client(wanted, timeout, follow_redirects, forget_cookies=True)
    clients[name] = made
    return made


def oauth_client(client_id: str, client_secret: str, redirect_uri: str, *, scope: str = "openid profile email") -> AsyncOAuth2Client:
    """Een kortlevende OIDC-client; de aanroeper sluit hem met `async with` na de code-uitwisseling."""
    return AsyncOAuth2Client(
        client_id,
        client_secret,
        redirect_uri=redirect_uri,
        scope=scope,
        code_challenge_method="S256",
        headers=_headers(None),
        timeout=15.0,
        follow_redirects=False,
        trust_env=True,
        verify=_verify(),
        event_hooks=audit.httpx_hooks(),
    )


def _verify() -> ssl.SSLContext | bool:
    """De TLS-controle: REQUESTS_CA_BUNDLE, anders CURL_CA_BUNDLE (een bestand of een map met CA's), zoals requests die las.

    Zonder die twee `True`: dan kiest httpx met `trust_env` zelf SSL_CERT_FILE, SSL_CERT_DIR of de CA's van certifi. We lezen
    de omgeving bij het maken van de client."""
    bundle: str = (environ.get("REQUESTS_CA_BUNDLE") or environ.get("CURL_CA_BUNDLE") or "").strip()
    if not bundle:
        return True
    if Path(bundle).is_dir():
        return ssl.create_default_context(capath=bundle)
    return ssl.create_default_context(cafile=bundle)


CONNECT_SECONDS: float = 10.0  # per adres, als een naam er meer heeft
MAX_REDIRECTS: int = 20  # de standaard van httpx
PUBLIC_REDIRECTS: int = 10


class _PublicBackend(httpcore.AsyncNetworkBackend):
    """Legt verbindingen naar openbare adressen: zoekt de naam op, controleert elk adres en verbindt met precies zo'n adres.

    Zo zit er geen tweede DNS-vraag tussen de controle en de verbinding. De Host-header, SNI en de controle van het certificaat
    houden de naam uit de URL: httpcore geeft hier alleen de TCP-verbinding uit handen."""

    def __init__(self, network: httpcore.AsyncNetworkBackend) -> None:
        self._network: httpcore.AsyncNetworkBackend = network

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            addresses: list[str] = await urls.public_addresses(host, port)
        except urls.UnknownHost as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        limit: float = CONNECT_SECONDS if timeout is None else min(timeout, CONNECT_SECONDS)
        failure: Exception | None = None
        for address in addresses:
            try:
                return await self._network.connect_tcp(address, port, timeout=limit, local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failure = exc
        raise failure or httpcore.ConnectError("geen adres")

    async def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None) -> Any:
        raise httpcore.ConnectError("alleen openbare adressen")

    async def sleep(self, seconds: float) -> None:
        await self._network.sleep(seconds)


class _PublicTransport(httpx.AsyncHTTPTransport):
    """De transportlaag van httpx met `_PublicBackend` eronder. httpx heeft daar geen argument voor, dus we vervangen zijn pool.
    Heet die in een nieuwe versie anders, dan start de client niet, in plaats van zonder controle door te gaan."""

    def __init__(self) -> None:
        super().__init__(verify=_verify())
        if not isinstance(getattr(self, "_pool", None), httpcore.AsyncConnectionPool):
            raise RuntimeError("http_client: deze versie van httpx heeft geen bekende verbindingspool")
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=_verify()),
            max_connections=10,
            network_backend=_PublicBackend(httpcore.AnyIOBackend()),
        )


async def _require_public(request: httpx.Request) -> None:
    """De request-hook van een sessie met `public_only`: hij loopt voor de eerste stap en voor elke doorverwijzing."""
    await urls.check_public_url(str(request.url))


def _new_client(
    headers: httpx.Headers,
    timeout: float | httpx.Timeout,
    follow_redirects: bool,
    forget_cookies: bool,
    public_only: bool = False,
) -> httpx.AsyncClient:
    """Een client met de regels van dit module. `forget_cookies` voor de gedeelde clients, een sessie houdt haar jar."""
    hooks: Mapping[str, list[audit.HttpxHook]] = audit.httpx_hooks()
    request_hooks: list[audit.HttpxHook] = list(hooks["request"])
    if public_only:
        request_hooks.insert(0, _require_public)  # vooraan: een geweigerd adres is geen uitgaand verzoek in het auditlog
    response_hooks: list[audit.HttpxHook] = list(hooks["response"])

    async def drop_cookies(_response: httpx.Response) -> None:
        # httpx heeft geen schakelaar voor cookies: hij bewaart ze vlak voor de response-hooks. Deze hook staat
        # vooraan en heeft geen `await`, dus geen ander verzoek op deze client kan de cookie nog oppikken. Ook
        # een doorverwijzing binnen hetzelfde verzoek krijgt de cookie daardoor niet mee.
        made.cookies.clear()

    if forget_cookies:
        response_hooks.insert(0, drop_cookies)
    made: httpx.AsyncClient = httpx.AsyncClient(
        headers=headers,
        timeout=timeout,
        follow_redirects=follow_redirects,
        trust_env=True,
        verify=_verify(),
        event_hooks={"request": request_hooks, "response": response_hooks},
        max_redirects=PUBLIC_REDIRECTS if public_only else MAX_REDIRECTS,
        # Achter een proxy uit de omgeving legt de proxy de verbinding: dan blijft het bij de controle in `_require_public`.
        transport=_PublicTransport() if public_only and not urls.uses_proxy() else None,
    )
    return made


@asynccontextmanager
async def session(
    name: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float | httpx.Timeout = 30.0,
    follow_redirects: bool = True,
    public_only: bool = False,
) -> AsyncIterator[httpx.AsyncClient]:
    """Een kortlevende client met een eigen cookiejar, voor een keer ophalen van een pagina die de gebruiker opgaf.

    Gebruik hem als de doorverwijzingen van die pagina hun eigen cookies nodig hebben: een site die bij een 302 een cookie
    zet (toestemming, een cookiecontrole) en die bij de volgende stap terug verwacht. De gedeelde `client()` wist elke
    cookie na elk antwoord en zou dan op de verkeerde pagina of in een lus eindigen. Verder gelden dezelfde regels als
    bij `client()`: `DEFAULT_USER_AGENT` tenzij `headers` een eigen `User-Agent` geven, de omgeving voor proxy en CA's,
    en de hooks van het auditlog.

    De jar hoort bij deze ene client, die bij het verlaten van het `async with`-blok sluit. Een cookie komt dus nooit bij
    een ander verzoek terecht, ook niet bij een volgende `session()` met dezelfde naam. `name` is alleen voor het
    logboek, er wordt niets onder bewaard.

    `public_only` voor een adres dat van buiten komt: elke stap, ook na een doorverwijzing, gaat alleen naar een openbaar adres
    (`urls.check_public_url`), met hooguit `PUBLIC_REDIRECTS` doorverwijzingen. Anders een `urls.UnsafeUrl`. Met
    `MEALIESHOPPER_ALLOW_LOCAL_IMPORTS` geldt dat niet.
    """
    public_only = public_only and not urls.local_imports_allowed()
    logger.debug("Sessie %s geopend", name)
    async with _new_client(_headers(headers), timeout, follow_redirects, forget_cookies=False, public_only=public_only) as made:
        yield made


async def aclose_all() -> None:
    """Sluit alle clients van de lopende event loop en vergeet ze."""
    clients: dict[str, httpx.AsyncClient] = _clients.pop(asyncio.get_running_loop(), {})
    for made in clients.values():
        await made.aclose()


def reset() -> None:
    """Vergeet alle clients van alle loops, zonder ze te sluiten (tests)."""
    _clients.clear()
