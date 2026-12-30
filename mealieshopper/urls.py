"""Een openbare http(s)-URL die de app voor een gebruiker mag ophalen.

Een recept importeren haalt een adres op dat de gebruiker (of een assistent via de MCP-server) opgeeft. Een adres op het eigen
netwerk hoort daar niet bij: dat zou de server zelf naar Mealie, een NAS of een router laten kijken. `public_http_url` laat alleen
http en https door en weigert lokale en interne hostnamen en niet-openbare IP-adressen, zonder iets op te zoeken.

`check_public_url` zoekt de naam daarna ook op: elk adres dat DNS geeft moet openbaar zijn. Haalt de app de pagina zelf op
(`http_client.session(public_only=True)`), dan geldt die controle bij elke doorverwijzing, en gaat de verbinding naar een adres dat
net is gecontroleerd (`public_addresses`). Wat Mealie zelf ophaalt, valt daarbuiten: daarvan controleren we alleen de link vooraf.

Wie recepten van een site op het eigen netwerk importeert, zet `MEALIESHOPPER_ALLOW_LOCAL_IMPORTS=true`. De gekoppelde Mealie gaat
niet langs deze regels: die mag altijd op het eigen netwerk staan.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from os import environ
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies

from .i18n import tr

# Namen die alleen binnen je eigen netwerk bestaan (ook onboarding.py gebruikt deze lijst voor de passkey-uitleg).
PRIVATE_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".lan",
    ".home",
    ".home.arpa",
    ".internal",
    ".localdomain",
    ".intranet",
    ".private",
    ".corp",
    ".box",
    ".svc",
    ".cluster.local",
)

SCHEME_MESSAGE: str = "Geef een recept-URL op die met http:// of https:// begint"
PRIVATE_MESSAGE: str = "Dit adres staat op een eigen netwerk. Importeer alleen recepten van het internet."
PRIVATE_MESSAGE_EN: str = "This address is on a private network. Only import recipes from the internet."
UNKNOWN_MESSAGE: str = "Dit adres is niet gevonden. Controleer de link."
LOOKUP_SECONDS: float = 10.0

# IPv6-adressen waar een IPv4-adres in zit (NAT64, RFC 6052): dat adres telt.
NAT64: ipaddress.IPv6Network = ipaddress.IPv6Network("64:ff9b::/96")


class UnsafeUrl(ValueError):
    """Geen openbaar http(s)-adres: de melding is de reden, in de taal van de gebruiker."""


class UnknownHost(UnsafeUrl):
    """DNS kent de naam niet (of antwoordt niet)."""


def local_imports_allowed() -> bool:
    """Of recepten van het eigen netwerk mogen komen (`MEALIESHOPPER_ALLOW_LOCAL_IMPORTS`, standaard niet)."""
    return environ.get("MEALIESHOPPER_ALLOW_LOCAL_IMPORTS", "").strip().lower() in {"1", "true", "yes", "on"}


def uses_proxy() -> bool:
    """Of uitgaande verzoeken via een proxy uit de omgeving gaan (HTTP_PROXY, HTTPS_PROXY, ALL_PROXY)."""
    found: dict[str, str] = getproxies()
    return any(found.get(scheme) for scheme in ("http", "https", "all"))


def public_address(value: str) -> bool:
    """Of een IP-adres op het openbare internet ligt. Van een IPv6-adres met een IPv4-adres erin telt ook dat IPv4-adres."""
    try:
        address: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        inner: ipaddress.IPv4Address | None = address.ipv4_mapped or address.sixtofour
        if inner is None and address in NAT64:
            inner = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if inner is not None:
            return public_address(str(inner))
    return address.is_global and not address.is_multicast and not address.is_unspecified and not address.is_reserved


async def _lookup(host: str, port: int) -> list[str]:
    """De IP-adressen van `host`, opgezocht in een thread van de loop: de event loop wacht er niet op."""
    found = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), LOOKUP_SECONDS)
    return list(dict.fromkeys(str(entry[4][0]) for entry in found))


async def public_addresses(host: str, port: int) -> list[str]:
    """De adressen van `host` (IPv4 eerst), als ze allemaal openbaar zijn. Een `UnsafeUrl` als er een op het eigen netwerk ligt,
    een `UnknownHost` als DNS niets geeft."""
    if private_host(host):
        raise UnsafeUrl(tr(PRIVATE_MESSAGE, PRIVATE_MESSAGE_EN))
    try:
        found: list[str] = await _lookup(host.strip("[]"), port)
    except (OSError, UnicodeError) as exc:  # TimeoutError is een OSError
        raise UnknownHost(tr(UNKNOWN_MESSAGE, "This address was not found. Check the link.")) from exc
    if not found:
        raise UnknownHost(tr(UNKNOWN_MESSAGE, "This address was not found. Check the link."))
    if not all(public_address(address) for address in found):
        raise UnsafeUrl(tr(PRIVATE_MESSAGE, PRIVATE_MESSAGE_EN))
    return sorted(found, key=lambda address: ":" in address)


async def check_public_url(value: Any) -> str:
    """`public_http_url`, en daarna ook de adressen die DNS voor de naam geeft. Geeft de gestripte URL terug."""
    url: str = public_http_url(value)
    if local_imports_allowed():
        return url
    parts = urlsplit(url)
    try:
        await public_addresses(parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80))
    except UnknownHost:
        if not uses_proxy():  # achter een proxy zoekt de proxy de naam op, en kan DNS hier ontbreken
            raise
    return url


def private_host(hostname: str) -> bool:
    """Een adres op je eigen netwerk: localhost, een lokaal domein, een naam zonder punt, een niet-openbaar IP-adres, of een
    getal dat geen canoniek adres is ("127.1", "0x7f.0.0.1", "0177.0.0.1": de resolver maakt daar wel een adres van)."""
    host: str = hostname.strip("[]").rstrip(".").casefold()
    if host == "localhost" or host.endswith(PRIVATE_SUFFIXES) or "." not in host and ":" not in host:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        last: str = host.rsplit(".", 1)[-1]
        return last.isdigit() or last.startswith("0x")  # een numerieke naam die niet canoniek is: weigeren
    return not public_address(str(address))


def public_http_url(value: Any) -> str:
    """De URL, gestript, als het een openbaar http(s)-adres is (of met `MEALIESHOPPER_ALLOW_LOCAL_IMPORTS` een lokaal adres).
    Anders `UnsafeUrl` met de reden."""
    url: str = value.strip() if isinstance(value, str) else ""
    try:
        parts = urlsplit(url)
        host: str = parts.hostname or ""
        valid: bool = parts.scheme in ("http", "https") and bool(host) and parts.port != 0 and "\\" not in parts.netloc
    except ValueError:  # een onmogelijke poort of een half IPv6-adres
        valid = False
    if not valid:
        raise UnsafeUrl(tr(SCHEME_MESSAGE, "Give a recipe URL that starts with http:// or https://"))
    if private_host(host) and not local_imports_allowed():
        raise UnsafeUrl(tr(PRIVATE_MESSAGE, PRIVATE_MESSAGE_EN))
    return url
