"""Forwarded-headers voor ASGI: de vervanger van werkzeugs `ProxyFix(x_for=1, x_proto=1, x_host=1, x_port=1)`.

Achter een reverse proxy (SWAG, nginx) ziet de app anders `http`, de interne hostnaam en het adres van de proxy. Deze
middleware zet het schema, de host, de poort en het client-adres uit `X-Forwarded-*` in de scope voordat Quart er een
verzoek van maakt. Zonder zulke headers gaat de scope onaangeroerd door.

Alleen de headers van een vertrouwde proxy tellen: het adres dat rechtstreeks verbinding maakt, staat in
`MEALIESHOPPER_TRUSTED_PROXIES` (adressen en netwerken met een komma ertussen), standaard elk privé-adres. Van elk ander adres
haalt de middleware de `X-Forwarded-*`-headers uit de scope, zodat ook code die ze zelf leest (`auth.request_origin`,
`server_settings.detected_base_url`) dezelfde beslissing volgt.
"""

import ipaddress
import logging
import os
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

Scope = MutableMapping[str, Any]
ASGIApp = Callable[[Scope, Callable[..., Awaitable[Any]], Callable[..., Awaitable[Any]]], Awaitable[None]]

log: logging.Logger = logging.getLogger(__name__)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

TRUSTED_PROXIES_ENV: str = "MEALIESHOPPER_TRUSTED_PROXIES"
# Het eigen netwerk: loopback, de privé-reeksen, link-local en ULA.
LOCAL_NETWORKS: tuple[IPNetwork, ...] = tuple(
    ipaddress.ip_network(text)
    for text in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")
)
# Een proxy mag ook via Tailscale of een ander overlay-netwerk in 100.64.0.0/10 komen: dat werkte voor deze instelling er was.
DEFAULT_TRUSTED_PROXIES: tuple[IPNetwork, ...] = (*LOCAL_NETWORKS, ipaddress.ip_network("100.64.0.0/10"))

DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443, "ws": 80, "wss": 443}
WEBSOCKET_SCHEMES: dict[str, str] = {"http": "ws", "https": "wss"}


def _parse_port(value: str) -> int | None:
    """Een poort uit een header: alleen ASCII-cijfers (`int()` weigert bv. "²") en 1 tot en met 65535, anders None."""
    text: str = value.strip()
    # Eerst de lengte: int() weigert meer dan 4300 cijfers met een ValueError.
    if len(text) <= 5 and text.isascii() and text.isdigit() and 1 <= int(text) <= 65535:
        return int(text)
    return None


def _split_host(value: str) -> tuple[str, int | None]:
    """Splitst "host:poort" (ook "[::1]:poort") in host en poort. Een ongeldige poort telt als afwezig."""
    host: str = value.strip()
    if host.startswith("["):
        end: int = host.find("]")
        rest: str = host[end + 1 :]
        host = host[: end + 1]
    else:
        host, _, rest = host.partition(":")
        rest = f":{rest}" if rest else ""
    return host, _parse_port(rest[1:]) if rest.startswith(":") else None


def parse_address(text: str | None) -> IPAddress | None:
    """Het IP-adres in `text`, ook met een poort erachter ("1.2.3.4:5", "[::1]:5"). Een IPv4-adres in IPv6-vorm wordt IPv4."""
    value: str = (text or "").strip()
    if value.startswith("["):
        value = value[1:].partition("]")[0]
    elif value.count(":") == 1:
        value = value.partition(":")[0]
    try:
        address: IPAddress = ipaddress.ip_address(value)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _within(address: IPAddress, networks: tuple[IPNetwork, ...]) -> bool:
    return any(address in network for network in networks)


def is_local_address(text: str | None) -> bool:
    """Of een client-adres op het eigen netwerk staat. Zonder adres (een Unix-socket, de testclient) komt het verzoek van deze
    machine; een tekst die geen adres is, telt niet als eigen netwerk."""
    if not text or text == "<local>":
        return True
    address: IPAddress | None = parse_address(text)
    return address is not None and _within(address, LOCAL_NETWORKS)


def address_group(text: str | None) -> str:
    """Het adres waaronder een grens per adres telt: bij IPv6 het netwerk van een aansluiting (/64), want daarin wisselt een
    toestel vrij van adres."""
    address: IPAddress | None = parse_address(text)
    if address is None:
        return (text or "onbekend")[:64]
    if address.version == 6:
        return str(ipaddress.ip_network((int(address), 64), strict=False))
    return str(address)


def trusted_proxies(value: str | None = None) -> tuple[IPNetwork, ...]:
    """De netwerken uit `MEALIESHOPPER_TRUSTED_PROXIES`. Leeg is de standaard, `none` vertrouwt geen enkele proxy. Een onleesbaar
    deel valt weg met een melding in het log; blijft er niets over, dan telt geen enkele proxy."""
    raw: str = (os.environ.get(TRUSTED_PROXIES_ENV, "") if value is None else value).strip()
    if not raw:
        return DEFAULT_TRUSTED_PROXIES
    found: list[IPNetwork] = []
    for part in (item.strip() for item in raw.split(",")):
        if not part or part.lower() == "none":
            continue
        try:
            found.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            log.warning("%s: %r is geen IP-adres of netwerk en telt niet mee", TRUSTED_PROXIES_ENV, part)
    return tuple(found)


class ForwardedHeaders:
    def __init__(self, app: ASGIApp, *, hops: int = 1, trusted: tuple[IPNetwork, ...] | None = None) -> None:
        if hops < 1:
            raise ValueError("hops moet minstens 1 zijn, anders telt de eerste (te vervalsen) waarde")
        self.app: ASGIApp = app
        self.hops: int = hops
        self.trusted: tuple[IPNetwork, ...] = trusted_proxies() if trusted is None else trusted
        self._warned: bool = False

    async def __call__(self, scope: Scope, receive: Callable[..., Awaitable[Any]], send: Callable[..., Awaitable[Any]]) -> None:
        if scope["type"] in ("http", "websocket"):
            scope = self._rewrite(scope) if self._trusts(scope.get("client")) else self._strip(scope)
        await self.app(scope, receive, send)

    def _trusts(self, client: Any) -> bool:
        """Of het adres dat rechtstreeks verbinding maakt een vertrouwde proxy is. Zonder IP-adres is het een proces op deze
        machine (een Unix-socket)."""
        address: IPAddress | None = parse_address(str(client[0])) if client else None
        return address is None or _within(address, self.trusted)

    def _strip(self, scope: Scope) -> Scope:
        """De scope zonder `X-Forwarded-*`: die headers komen niet van een vertrouwde proxy."""
        headers = list(scope.get("headers", ()))
        kept = [(name, value) for name, value in headers if not name.lower().startswith(b"x-forwarded-")]
        if len(kept) == len(headers):
            return scope
        if not self._warned:
            self._warned = True
            log.warning(
                "X-Forwarded-headers van %s tellen niet mee: dat adres is geen vertrouwde proxy. Is het je reverse proxy, zet het dan in %s.",
                scope["client"][0],
                TRUSTED_PROXIES_ENV,
            )
        return {**scope, "headers": kept}

    def _last_hops(self, value: str | None) -> str | None:
        """De `hops`-de waarde van achteren (zoals `ProxyFix._get_real_value`), of None als er minder waarden zijn dan `hops`.

        Geldt voor elke forwarded-header: de proxy voegt zijn waarde achteraan toe, dus alles ervoor kan de client vervalsen."""
        if not value:
            return None
        parts: list[str] = [part.strip() for part in value.split(",") if part.strip()]
        return parts[-self.hops] if len(parts) >= self.hops else None

    def _rewrite(self, scope: Scope) -> Scope:
        headers: dict[str, str] = {}
        for name, value in scope.get("headers", ()):
            key: str = name.decode("latin-1").lower()
            text: str = value.decode("latin-1")
            # Herhaalde regels van een forwarded-header tellen als een kommalijst (zoals ProxyFix), in volgorde van binnenkomst.
            headers[key] = f"{headers[key]},{text}" if key in headers and key.startswith("x-forwarded-") else headers.get(key, text)
        forwarded_for: str | None = self._last_hops(headers.get("x-forwarded-for"))
        proto: str = (self._last_hops(headers.get("x-forwarded-proto")) or "").lower()
        host_value: str = self._last_hops(headers.get("x-forwarded-host")) or ""
        port_value: str = self._last_hops(headers.get("x-forwarded-port")) or ""
        if not (forwarded_for or proto or host_value or port_value):
            return scope

        new: dict[str, Any] = dict(scope)  # ondiepe kopie: de scope van de server zelf blijft zoals hij was
        scheme: str = new.get("scheme", "http")
        if proto in ("http", "https"):
            scheme = WEBSOCKET_SCHEMES[proto] if scope["type"] == "websocket" else proto
            new["scheme"] = scheme
        if forwarded_for:
            client: Any = scope.get("client")
            new["client"] = (forwarded_for, client[1] if client else 0)
        if host_value or port_value:
            old_host, old_port = _split_host(headers.get("host", ""))
            host, host_port = _split_host(host_value) if host_value else (old_host, old_port)
            port: int | None = _parse_port(port_value) or host_port
            if port is None:
                port = DEFAULT_PORTS.get(scheme, 80)
            new["server"] = (host, port)
            if host:
                shown: str = host if port == DEFAULT_PORTS.get(scheme) else f"{host}:{port}"
                new["headers"] = [(n, v) for n, v in scope["headers"] if n.lower() != b"host"] + [(b"host", shown.encode("latin-1"))]
        return new
