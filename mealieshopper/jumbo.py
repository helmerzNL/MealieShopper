"""Jumbo: onofficiële app-API, op dezelfde manier gebruikt als de Jumbo-app en -website zelf.

Jumbo heeft geen officiële API. Sinds de eerdere REST-koppeling (v1.2.0, verwijderd) gebruikt Jumbo
Auth0 (`auth.jumbo.com`, PKCE) en één GraphQL-adres (`www.jumbo.com/api/graphql`). De constanten en de
vorm van de aanroepen volgen het community-project `jumbo-mcp` (MIT) en de beschrijving van `jumbo-cli`;
`jumbo_explore.py` toont welke vorm de antwoorden nu hebben als Jumbo iets wijzigt.

Koppelen werkt zoals bij AH, zonder headless browser: de beheerder logt in zijn eigen browser in (daar
lost die de bot-controle van Jumbo zelf op) en plakt de regel `jumbo://callbacks/login?code=...` uit de
console. Wij ruilen die code in voor een refresh-token en bewaren alleen dat, versleuteld; nooit een
wachtwoord. Jumbo kan een server-IP weigeren; de verkenner meldt dat.

Net als bij Picnic schrijft `add_to_cart` direct in het echte winkelmandje en plaatst nooit een bestelling. Pas je een open
bestelling aan (`start_amend`, #367), dan is dat het aanpasmandje van die bestelling; opslaan doe je zelf op jumbo.com.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import json
import re
import secrets
import time
import weakref
from typing import Any
from urllib.parse import urlencode

import httpx

from . import auth, connector_status, deals, http_client, tasks
from .ah import extract_oauth_code, has_oauth_code_param
from .i18n import tr
from .packs import assess_packs, normalize_quantity

AUTH_BASE = "https://auth.jumbo.com"
CLIENT_ID = "JxF3wi1b7MOTd9qXutaxqd9uHt4KmG3U"
AUDIENCE = "https://jumbo.com/web"
SCOPE = "openid profile email offline_access"
REDIRECT_URI = "jumbo://callbacks/login"
GRAPHQL_URL = "https://www.jumbo.com/api/graphql"
SITE_URL = "https://www.jumbo.com"
CLIENT_VERSION = "master-v39.2.0-web"
BASKET_CLIENT = "JUMBO_WEB-basket"
# Auth0 vraagt om een mobiele browser, de GraphQL-kant om een gewone desktopbrowser (zoals jumbo-mcp).
AUTH_USER_AGENT = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"
WEB_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

REFRESH_SECRET = "JUMBO_REFRESH_TOKEN"
PENDING_SECRET = "JUMBO_PENDING_LOGIN"
PENDING_TTL_SECONDS = 1800  # zo lang mag het inloggen in de browser duren
TOKEN_MARGIN_SECONDS = 1800  # ruim voor het verlopen (24 uur) al vernieuwen

_STATE_RE = re.compile(r"(?:^|[?&#\s'\"(])state=([^&\s'\"<>)]+)")
_REFRESH_TOKEN_RE = re.compile(r"^v\d+\.\S+$")
# Een kale code (zonder `code=` ervoor): een stuk van letters, cijfers en `-_.~%`, zonder spaties, `=` of `/`.
_BARE_CODE_RE = re.compile(r"^[\w\-.~%]{8,300}$")
# Na het inloggen stuurt Auth0 de browser eerst naar dit tussenadres; pas het antwoord daarop verwijst naar `jumbo://`.
_RESUME_PATH = "/authorize/resume"


class JumboAuthError(RuntimeError):
    """De koppeling is verlopen of geweigerd."""


_access_cache: dict[str, Any] = {"token": "", "expires_at": 0.0}

# Het slot rond het vernieuwen van het toegangstoken, per event loop: een `asyncio.Lock` hoort bij de loop waarin hij
# voor het eerst wacht. In de app is er een loop per proces, de tests draaien elk een eigen loop. Zonder slot vernieuwen
# twee gelijktijdige verzoeken allebei, met hetzelfde refresh-token, terwijl Auth0 dat token bij elke vernieuwing kan
# vervangen.
_refresh_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _refresh_lock() -> asyncio.Lock:
    """Het slot van de lopende event loop voor het vernieuwen van `_access_cache`."""
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    lock: asyncio.Lock | None = _refresh_locks.get(loop)
    if lock is None:
        lock = _refresh_locks[loop] = asyncio.Lock()
    return lock


def _cached_access_token() -> str:
    """Het bewaarde toegangstoken als het nog geldig is, anders een lege tekst."""
    if _access_cache["token"] and time.time() < _access_cache["expires_at"]:
        return _access_cache["token"]
    return ""


def _not_linked() -> RuntimeError:
    return connector_status.NotLinked(
        tr(
            "Jumbo account niet gekoppeld. De beheerder koppelt het bij Instellingen > Koppelen > Jumbo.",
            "Jumbo account not linked. The admin links it under Settings > Link > Jumbo.",
        )
    )


class JumboBlocked(RuntimeError):
    """Jumbo weigert de aanvraag (`where`: 403, 429, of geen JSON terug). Bij 403 en 429 helpt aandringen niet."""

    def __init__(self, message: str, where: str = "") -> None:
        super().__init__(message)
        self.where = where

    @property
    def refused(self) -> bool:
        """Een firewall of te veel verzoeken: stop, ook met een andere clientnaam."""
        return self.where in ("403", "429")


def _blocked(where: str) -> RuntimeError:
    return JumboBlocked(
        tr(
            f"Jumbo weigert het verzoek ({where}). Jumbo weert soms server- en datacenter-adressen; "
            "probeer het later opnieuw of vanaf een thuisnetwerk.",
            f"Jumbo refuses the request ({where}). Jumbo sometimes blocks server and datacenter addresses; try again later or from a home network.",
        ),
        where,
    )


# --- koppelen (Auth0 met PKCE) --------------------------------------------------------------


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


async def start_login() -> str:
    """Maak de inlog-URL en bewaar de PKCE-gegevens kort, zodat de code later ingeruild kan worden."""
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(16)
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "response_mode": "query",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPE,
        "audience": AUDIENCE,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode("ascii")).digest()),
        "code_challenge_method": "S256",
        "state": state,
        "nonce": secrets.token_urlsafe(16),
        "platform": "mobile",
        "prompt": "login",
    }
    await auth.set_secret(PENDING_SECRET, json.dumps({"verifier": verifier, "state": state, "at": time.time()}))
    return f"{AUTH_BASE}/authorize?{urlencode(params)}"


async def _pending() -> dict[str, Any]:
    raw = await auth.get_secret(PENDING_SECRET)
    try:
        pending = json.loads(raw) if raw else {}
    except ValueError:
        pending = {}
    if not pending.get("verifier") or time.time() - float(pending.get("at") or 0) > PENDING_TTL_SECONDS:
        # Een `JumboAuthError` (nog steeds een `RuntimeError`): de route toont de tekst, in plaats van het algemene "Jumbo fout".
        raise JumboAuthError(
            tr(
                "Geen lopende Jumbo-login of de login is te oud. Kies opnieuw 'Inloggen bij Jumbo'.",
                "No Jumbo login in progress, or it has expired. Choose 'Log in to Jumbo' again.",
            )
        )
    return pending


def _client() -> httpx.AsyncClient:
    """De client voor Auth0 en GraphQL van Jumbo. Elk verzoek geeft zelf zijn User-Agent mee (`AUTH_USER_AGENT` of
    `WEB_USER_AGENT`), zoals voorheen. Doorverwijzingen volgen, zoals requests deed."""
    return http_client.client("jumbo")


async def _auth_post(payload: dict[str, str]) -> dict[str, Any]:
    response: httpx.Response = await _client().post(
        f"{AUTH_BASE}/oauth/token",
        json=payload,
        headers={"Content-Type": "application/json", "User-Agent": AUTH_USER_AGENT},
        timeout=30,
    )
    if response.status_code == 403:
        raise _blocked("403")
    if response.status_code >= 400:
        detail = response.text[:300]
        if response.status_code in {400, 401} and ("invalid_grant" in detail or "expired" in detail.lower()):
            raise JumboAuthError(
                tr(
                    "Jumbo wijst de code of het token af: ze zijn verlopen of al gebruikt. Log opnieuw in en plak de nieuwe regel direct.",
                    "Jumbo rejects the code or token: it has expired or was already used. Log in again and paste the new line right away.",
                )
            )
        raise RuntimeError(f"{response.status_code}: {detail}")
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError(tr("Jumbo gaf een antwoord in een onbekend formaat", "Jumbo returned an answer in an unknown format")) from exc
    if not isinstance(data, dict):
        raise RuntimeError(tr("Jumbo gaf een antwoord in een onbekend formaat", "Jumbo returned an answer in an unknown format"))
    if not data.get("access_token"):
        raise RuntimeError(tr("Jumbo gaf geen toegangstoken terug", "Jumbo returned no access token"))
    return data


async def _remember_tokens(data: dict[str, Any], used_refresh: str = "") -> None:
    _access_cache["token"] = data["access_token"]
    _access_cache["expires_at"] = time.time() + int(data.get("expires_in") or 86400) - TOKEN_MARGIN_SECONDS
    new = str(data.get("refresh_token") or "").strip()
    if new and new != used_refresh:
        await auth.set_secret(REFRESH_SECRET, new)  # Auth0 kan het refresh-token bij elke vernieuwing vervangen


def _require_code(text: str) -> None:
    """Weiger geplakte tekst waar geen code in staat, met een melding die zegt waar de code wel te vinden is.

    Volgens melding #347 toont de console (Firefox) alleen `Prevented navigation to "https://auth.jumbo.com/authorize/resume?state=..."`: het
    adres waarmee de navigatie begon, niet dat van de doorverwijzing naar `jumbo://`. De code staat dan alleen in de
    `Location`-header van het antwoord op dat verzoek (tabblad Netwerk). Het `state=` in dat tussenadres is een eigen
    waarde van Auth0 en nooit die van onze inlogpoging; zonder deze controle meldt `link_account` dan ten onrechte "een
    andere inlogpoging", en wie zonder `https://` plakt, begrijpt er nog minder van.
    """
    if has_oauth_code_param(text):
        return
    if _RESUME_PATH in text:
        raise JumboAuthError(
            tr(
                "Dit is het tussenadres van Jumbo (…/authorize/resume), niet de code. De code staat niet in dit adres. Sommige browsers, zoals Firefox, laten "
                "hem ook niet in de console zien: open het tabblad Netwerk voordat je inlogt, kies daar het verzoek 'resume?state=...' en kopieer in de "
                "antwoordheaders de regel 'Location: jumbo://callbacks/login?code=...'.",
                "This is Jumbo's intermediate address (…/authorize/resume), not the code. The code is not in this address. Some browsers, such as Firefox, "
                "do not show it in the console either: open the Network tab before you log in, pick the 'resume?state=...' request there and copy the line "
                "'Location: jumbo://callbacks/login?code=...' from the response headers.",
            )
        )
    if not _BARE_CODE_RE.match(text.strip("'\"` ")):
        raise JumboAuthError(
            tr(
                "In de geplakte tekst staat geen code. Plak de regel jumbo://callbacks/login?code=... (de code zelf of een refresh-token mag ook).",
                "The pasted text holds no code. Paste the jumbo://callbacks/login?code=... line (the code itself or a refresh token also works).",
            )
        )


async def link_account(value: str) -> dict[str, Any]:
    """Koppel vanuit de geplakte `jumbo://callbacks/login?code=...`-regel (of een los refresh-token)."""
    text = str(value or "").strip()
    if not text:
        raise ValueError(tr("Geen code of token opgegeven", "No code or token provided"))

    if _REFRESH_TOKEN_RE.match(text) and "code=" not in text:
        data = await _auth_post({"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": text, "audience": AUDIENCE, "scope": SCOPE})
        await auth.set_secret(REFRESH_SECRET, text)
        await _remember_tokens(data, used_refresh=text)
        return {"connected": True, "type": "refresh"}

    _require_code(text)
    pending = await _pending()
    pasted_state = _STATE_RE.search(text)
    if pasted_state and pasted_state.group(1) != pending.get("state"):
        raise JumboAuthError(
            tr(
                "Deze code hoort bij een andere inlogpoging. Kies opnieuw 'Inloggen bij Jumbo' en plak de nieuwe regel.",
                "This code belongs to a different login attempt. Choose 'Log in to Jumbo' again and paste the new line.",
            )
        )
    data = await _auth_post(
        {
            "grant_type": "authorization_code",
            "client_id": CLIENT_ID,
            "code": extract_oauth_code(text),
            "redirect_uri": REDIRECT_URI,
            "code_verifier": pending["verifier"],
            "audience": AUDIENCE,
            "scope": SCOPE,
        }
    )
    if not data.get("refresh_token"):
        raise RuntimeError(tr("Jumbo gaf geen refresh-token terug", "Jumbo returned no refresh token"))
    await _remember_tokens(data)
    await auth.delete_secret(PENDING_SECRET)
    return {"connected": True, "type": "code"}


async def configured_refresh_token() -> str:
    return await auth.get_secret(REFRESH_SECRET)


async def unlink() -> dict[str, Any]:
    await auth.delete_secret(REFRESH_SECRET)
    await auth.delete_secret(PENDING_SECRET)
    _access_cache.update(token="", expires_at=0.0)
    connector_status.unlinked("jumbo")
    return {"connected": False}


async def get_access_token(force: bool = False) -> str:
    """Het toegangstoken, uit het geheugen of vernieuwd met het refresh-token.

    Wie op het slot wacht terwijl een ander vernieuwt, krijgt daarna het token van die ander, ook met `force`: dat is
    al het nieuwe token waar `force` om vroeg. Zo vernieuwen gelijktijdige verzoeken een keer.
    """
    seen: str = _access_cache["token"]
    if not force and _cached_access_token():
        return _access_cache["token"]
    # Vernieuwen en het nieuwe refresh-token bewaren lopen als eigen task (`tasks.shielded`), met het slot erin: een
    # geannuleerd verzoek breekt ze niet af, en wie op het slot wacht, komt pas na het bewaren aan de beurt.
    return await tasks.shielded(_refresh_access_token(force, seen))


async def _refresh_access_token(force: bool, seen: str) -> str:
    """Het toegangstoken vernieuwen en het vervangen refresh-token bewaren, achter het slot. `seen` is het token van voor
    het wachten: is het intussen vervangen, dan is dat het nieuwe token waar `force` om vroeg."""
    async with _refresh_lock():
        current: str = _cached_access_token()
        if current and (not force or current != seen):
            return current
        refresh: str = await configured_refresh_token()
        if not refresh:
            raise _not_linked()
        # `audience` en `scope` zijn nodig: zonder krijgt het token geen klant-id en weigert Jumbo het.
        data: dict[str, Any] = await _auth_post(
            {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": refresh, "audience": AUDIENCE, "scope": SCOPE}
        )
        await _remember_tokens(data, used_refresh=refresh)
        return _access_cache["token"]


async def status(verify: bool = False) -> dict[str, Any]:
    """Is er een koppeling, en klopt die nog? Geeft geen persoonsgegevens terug."""
    result: dict[str, Any] = {"connected": bool(await configured_refresh_token())}
    try:
        await _pending()
        result["loginPending"] = True
    except RuntimeError:
        result["loginPending"] = False
    if verify and result["connected"]:
        try:
            await get_access_token(force=True)
            result["verified"] = True
        except Exception as exc:  # noqa: BLE001 - de reden tonen we aan de beheerder
            result["verified"] = False
            result["error"] = type(exc).__name__
    return result


# --- GraphQL ----------------------------------------------------------------------------------


def _headers(token: str, client: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": WEB_USER_AGENT,
        "apollographql-client-name": client,
        "apollographql-client-version": CLIENT_VERSION,
        "x-source": client,
    }


def _looks_like_auth_failure(errors: list[Any]) -> bool:
    text = json.dumps(errors).lower()
    return any(word in text for word in ("unauthorized", "unauthenticated", "customer id", "401"))


def _is_schema_error(errors: list[Any]) -> bool:
    text = json.dumps(errors)
    return "GRAPHQL_VALIDATION_FAILED" in text or "Cannot query field" in text or "must have a selection" in text


class JumboSchemaError(RuntimeError):
    """Jumbo kent een veld of type uit de query niet (meer)."""


class JumboPersistedQueryError(JumboSchemaError):
    """Jumbo kent de hash van een opgeslagen query niet (meer): de website is waarschijnlijk vernieuwd."""


@connector_status.observe("jumbo", "api", authenticated=True, auth_errors=(JumboAuthError,))
async def _graphql(
    query: str | None,
    variables: dict[str, Any] | None,
    operation: str,
    client: str = BASKET_CLIENT,
    extensions: dict[str, Any] | None = None,
    method: str = "POST",
) -> dict[str, Any]:
    payload: dict[str, Any] = {"operationName": operation, "variables": variables or {}}
    if query is not None:
        payload["query"] = query
    if extensions:
        payload["extensions"] = extensions
    for attempt in (0, 1):
        headers = _headers(await get_access_token(force=attempt == 1), client)
        if method == "GET":
            # Zoals de website een opgeslagen query vraagt: alles in de querystring.
            params = {"operationName": operation}
            for key in ("variables", "extensions"):
                if key in payload:
                    params[key] = json.dumps(payload[key], separators=(",", ":"))
            if "query" in payload:
                params["query"] = payload["query"]
            response: httpx.Response = await _client().get(GRAPHQL_URL, params=params, headers=headers, timeout=30)
        else:
            response = await _client().post(GRAPHQL_URL, json=payload, headers=headers, timeout=30)
        if response.status_code in (403, 429):
            raise _blocked(str(response.status_code))
        if response.status_code == 401 and attempt == 0:
            continue  # het token kan net verlopen zijn: één keer vernieuwen
        if response.status_code >= 400:
            raise RuntimeError(f"{response.status_code}: {response.text[:500]}")
        try:
            body = response.json()
        except ValueError:
            raise _blocked("geen JSON terug / no JSON back") from None
        if not isinstance(body, dict):
            raise _blocked("onbekend antwoord / unknown response")
        errors = body.get("errors") or []
        if errors and attempt == 0 and _looks_like_auth_failure(errors):
            continue
        if errors:
            if _looks_like_auth_failure(errors):
                raise JumboAuthError(
                    tr(
                        "Jumbo-koppeling verlopen of geweigerd. Koppel opnieuw bij Instellingen > Koppelen > Jumbo.",
                        "Jumbo link expired or refused. Link again under Settings > Link > Jumbo.",
                    )
                )
            message = "; ".join(str(e.get("message") or e) for e in errors if isinstance(e, dict))[:400]
            if "PersistedQueryNotFound" in json.dumps(errors) or "PERSISTED_QUERY_NOT_FOUND" in json.dumps(errors):
                raise JumboPersistedQueryError("PersistedQueryNotFound")
            if _is_schema_error(errors):
                raise JumboSchemaError(message)
            raise RuntimeError(f"GraphQL: {message}")
        return body.get("data") or {}
    raise JumboAuthError(tr("Jumbo-koppeling geweigerd.", "Jumbo link refused."))


# --- producten ----------------------------------------------------------------------------------

# De zoekquery in drie stappen: eerst met pakmaat (`subtitle`) en plaatje, dan alleen pakmaat, dan de
# kale velden die zeker bestaan. Jumbo's schema is niet gedocumenteerd; een onbekend veld laat de hele
# query mislukken, dus we vallen terug op de volgende. De werkende stap onthouden we.
_SEARCH_CORE = """
    title
    sku
    link
    price { price promoPrice pricePerUnit { price } }
    availability { isAvailable }
    promotions { tags { text } }
"""
SEARCH_EXTRA_FIELDS = ("subtitle image", "subtitle", "")
_search_variant = 0
# De looptijd van een promotie: `start` en `end` zijn objecten, met de datum en tijd (met tijdzone) in `iso`. Met een echt
# antwoord van Jumbo bevestigd. Valt dit veld weg, dan zoeken we verder zonder looptijd (`_promo_dates`).
PROMOTION_DATES = "start { iso } end { iso }"
_promo_dates = True
_DATE_FIELD_ERROR = re.compile(r'[Ff]ield "(start|end|iso)"')


def _search_query(extra: str, dates: bool = True) -> str:
    core = _SEARCH_CORE.replace("tags { text } }", "tags { text } " + PROMOTION_DATES + " }") if dates else _SEARCH_CORE
    return (
        "query SearchProductsByKeyword($input: ProductSearchInput!) {\n"
        "  searchProducts(input: $input) {\n    count\n    products {" + core + f"      {extra}\n    }}\n  }}\n}}"
    )


def _image(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw or None
    if isinstance(raw, dict):
        return _image(raw.get("url") or raw.get("src"))
    if isinstance(raw, list) and raw:
        return _image(raw[0])
    return None


def _euros(cents: Any) -> float | None:
    return round(cents / 100, 2) if isinstance(cents, (int, float)) else None


def _promotion_period(raw: dict[str, Any], today: datetime.date | None = None) -> tuple[str | None, str | None]:
    """De looptijd (begin, einde) van een product als ISO-datums; (None, None) als Jumbo er geen noemt.

    Een product kan meerdere promoties hebben, bijvoorbeeld een weekactie en een seizoensactie. We nemen de promotie die nu
    loopt en het eerst eindigt, dat is de periode waarvoor de aanbieding zeker geldt. Loopt er nog geen, dan de eerstvolgende;
    zijn ze allemaal voorbij, dan de laatste.
    """
    today = today or datetime.date.today()
    periods = []
    for promotion in raw.get("promotions") or []:
        if not isinstance(promotion, dict):
            continue
        start = deals.parse_date((promotion.get("start") or {}).get("iso") if isinstance(promotion.get("start"), dict) else None)
        end = deals.parse_date((promotion.get("end") or {}).get("iso") if isinstance(promotion.get("end"), dict) else None)
        if start or end:
            periods.append((start, end))
    if not periods:
        return None, None
    far = datetime.date.max
    running = [p for p in periods if (p[0] is None or p[0] <= today) and (p[1] is None or p[1] >= today)]
    upcoming = [p for p in periods if p[0] is not None and p[0] > today]
    if running:
        start, end = min(running, key=lambda p: p[1] or far)
    elif upcoming:
        start, end = min(upcoming, key=lambda p: p[0])
    else:
        start, end = max(periods, key=lambda p: p[1] or datetime.date.min)
    return (start.isoformat() if start else None), (end.isoformat() if end else None)


def _product(raw: dict[str, Any]) -> dict[str, Any] | None:
    sku, title = raw.get("sku"), raw.get("title")
    if not sku or not title:
        return None
    price = raw.get("price") if isinstance(raw.get("price"), dict) else {}
    promo = price.get("promoPrice")
    tags = [
        str(tag.get("text"))
        for promotion in raw.get("promotions") or []
        if isinstance(promotion, dict)
        for tag in promotion.get("tags") or []
        if isinstance(tag, dict) and tag.get("text")
    ]
    link = raw.get("link")
    is_bonus = isinstance(promo, (int, float)) or bool(tags)
    regular = _euros(price.get("price"))
    product = {
        "id": str(sku),
        "title": str(title),
        "brand": None,
        # De verpakkingsgrootte staat in de ondertitel, of anders vaak in de naam ("Halfvolle melk 1 l").
        "unitSize": raw.get("subtitle") or str(title),
        "price": _euros(promo if isinstance(promo, (int, float)) else price.get("price")),
        "image": _image(raw.get("image")),
        "isBonus": is_bonus,
        "available": (raw.get("availability") or {}).get("isAvailable") is not False,
        "url": f"{SITE_URL}{link}" if isinstance(link, str) and link.startswith("/") else None,
    }
    if is_bonus:
        # De actietekst ("2 voor 5") en de gewone prijs, zodat `deals` kan uitrekenen wat de aanbieding inhoudt.
        valid_from, valid_until = _promotion_period(raw)
        product["promo"] = {
            "label": " | ".join(tags) or None,
            "priceBefore": regular if isinstance(promo, (int, float)) and regular and regular > _euros(promo) else None,
            "validFrom": valid_from,
            "validUntil": valid_until,
        }
    return product


def products_from_search(data: Any) -> list[dict[str, Any]]:
    found = ((data or {}).get("searchProducts") or {}).get("products") or []
    products = [_product(item) for item in found if isinstance(item, dict)]
    return [p for p in products if p]


@connector_status.observe("jumbo", "api", authenticated=True, auth_errors=(JumboAuthError,))
async def _search_data(term: str) -> dict[str, Any]:
    """Het ruwe antwoord van een zoekopdracht, met de terugvalstappen van de zoekquery."""
    global _search_variant, _promo_dates
    variables = {"input": {"searchType": "KEYWORD", "searchTerms": term}}
    last_error: Exception | None = None
    for step in range(_search_variant, len(SEARCH_EXTRA_FIELDS)):
        while True:
            try:
                data = await _graphql(_search_query(SEARCH_EXTRA_FIELDS[step], _promo_dates), variables, "SearchProductsByKeyword")
            except JumboSchemaError as exc:
                if _promo_dates and _DATE_FIELD_ERROR.search(str(exc)):
                    _promo_dates = False  # Jumbo kent de looptijd niet (meer): zoek verder zonder
                    continue
                last_error = exc
                break
            _search_variant = step
            return data
    raise RuntimeError(str(last_error))


async def search_products(query: str, limit: int = 5) -> list[dict[str, Any]]:
    term = str(query or "").strip()
    if not term:
        return []
    products = [p for p in products_from_search(await _search_data(term)) if p["available"]]
    return products[: max(1, limit)]


# --- aanbiedingen -------------------------------------------------------------------------------
# Jumbo heeft geen route die alle aanbiedingen in een keer geeft die wij kennen. Daarom zoeken we met de bekende
# zoekquery op veel gangbare termen en houden de producten over die een actieprijs of een actielabel hebben, zoals
# bij AH als de bonuspagina niets geeft. Het zijn dus de aanbiedingen die bij deze termen horen, niet per se alle.
OFFER_TERMS = (
    "kip",
    "gehakt",
    "vlees",
    "worst",
    "spek",
    "ham",
    "vis",
    "zalm",
    "garnalen",
    "kaas",
    "melk",
    "yoghurt",
    "kwark",
    "boter",
    "room",
    "ei",
    "brood",
    "beleg",
    "ontbijtgranen",
    "pasta",
    "rijst",
    "aardappel",
    "groente",
    "tomaat",
    "salade",
    "fruit",
    "banaan",
    "appel",
    "saus",
    "soep",
    "pizza",
    "diepvries",
    "ijs",
    "chips",
    "noten",
    "snoep",
    "chocolade",
    "koek",
    "koffie",
    "thee",
    "frisdrank",
    "sap",
    "water",
    "bier",
    "wijn",
    "olie",
    "kruiden",
    "bonen",
    "schoonmaak",
    "wasmiddel",
    "tandpasta",
    "shampoo",
    "luiers",
    "kattenvoer",
    "hondenvoer",
)
OFFER_WORKERS = 6  # zoveel zoekopdrachten tegelijk


def _offer(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Een aanbieding uit een zoekresultaat, of None als het product geen actie heeft."""
    sku, title = raw.get("sku"), raw.get("title")
    if not sku or not title or (raw.get("availability") or {}).get("isAvailable") is False:
        return None
    price = raw.get("price") if isinstance(raw.get("price"), dict) else {}
    promo = price.get("promoPrice") if isinstance(price.get("promoPrice"), (int, float)) else None
    tags = [
        str(tag.get("text")).strip()
        for promotion in raw.get("promotions") or []
        if isinstance(promotion, dict)
        for tag in promotion.get("tags") or []
        if isinstance(tag, dict) and tag.get("text")
    ]
    if promo is None and not tags:
        return None
    regular = price.get("price") if isinstance(price.get("price"), (int, float)) else None
    link = raw.get("link")
    valid_from, valid_until = _promotion_period(raw)
    return {
        "id": str(sku),
        "title": str(title),
        "brand": None,
        "unitSize": raw.get("subtitle") or None,
        "price": _euros(promo if promo is not None else regular),
        "priceBefore": _euros(regular) if promo is not None and regular is not None and regular > promo else None,
        "promoLabel": " · ".join(dict.fromkeys(tags)),
        "image": _image(raw.get("image")),
        "url": f"{SITE_URL}{link}" if isinstance(link, str) and link.startswith("/") else None,
        "validFrom": valid_from,
        "validUntil": valid_until,
    }


def offers_in_search(data: Any) -> list[dict[str, Any]]:
    found = ((data or {}).get("searchProducts") or {}).get("products") or []
    offers = [_offer(item) for item in found if isinstance(item, dict)]
    return [offer for offer in offers if offer]


@connector_status.observe("jumbo", "offers", authenticated=True, auth_errors=(JumboAuthError,))
async def get_offers() -> list[dict[str, Any]]:
    """De aanbiedingen die Jumbo bij de gangbare zoektermen laat zien. Vraagt een gekoppeld Jumbo-account."""
    errors: list[Exception] = []

    async def search(term: str) -> list[dict[str, Any]]:
        try:
            return offers_in_search(await _search_data(term))
        except JumboAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 - een term die mislukt mag de andere niet blokkeren
            errors.append(exc)
            return []

    found: dict[str, dict[str, Any]] = {}
    # Hooguit zes termen tegelijk, zoals de zes threads van voorheen, in de volgorde van `OFFER_TERMS`. Een
    # `JumboAuthError` annuleert de andere termen: die zouden allemaal op dezelfde verlopen koppeling stuiten.
    for offers in await tasks.map_bounded(OFFER_WORKERS, search, OFFER_TERMS):
        for offer in offers:
            found.setdefault(offer["id"], offer)
    if not found and errors:
        raise RuntimeError(str(errors[0])[:300]) from errors[0]
    return list(found.values())


async def search_product(query: str) -> dict[str, Any] | None:
    found = await search_products(query, 1)
    return found[0] if found else None


def candidate(product: dict[str, Any], quantity: Any, unit: Any) -> dict[str, Any]:
    """Zelfde vorm als de kandidaten die de AH- en Picnic-controlelijst toont."""
    packs, doubt = assess_packs(quantity, unit, product.get("unitSize"))
    return {
        "productId": product["id"],
        "title": product["title"],
        "brand": product.get("brand"),
        "unitSize": product.get("unitSize"),
        "price": product.get("price"),
        "image": product.get("image"),
        "isBonus": bool(product.get("isBonus")),
        "deal": deals.candidate_deal("jumbo", product),
        "url": product.get("url"),
        "packs": packs,
        "doubt": doubt,
    }


# --- mandje ---------------------------------------------------------------------------------------

_BASKET_LINES = """
      lines {
        sku
        id
        quantity
        details { title price { price promoPrice } }
      }
"""
# Jumbo heeft twee soorten mandje (#367): het gewone (`ECOMMERCE`), dat een nieuwe bestelling wordt, en het aanpasmandje
# (`AMENDORDER`) van een open bestelling die je aan het aanpassen bent (de knop "Aanpassen" op jumbo.com). Zolang een aanpassing
# loopt, geeft `activeBasket` het aanpasmandje, met het nummer van de bestelling in `orderId`. `addBasketLines` zet producten in
# het mandje van het `type` dat je meestuurt: met `ECOMMERCE` belanden ze dan in een nieuwe bestelling en blijft de open bestelling
# zoals hij was. Daarom vragen we eerst welk mandje actief is (`_basket_target`) en controleren we `type` en `orderId` in het
# antwoord. De veldnamen en mutaties komen uit de JavaScript van jumbo.com, uitgezocht door de melder van #367. Kent Jumbo `type`
# of `orderId` niet (meer), dan valt elke query terug op de variant zonder (`_graphql_variants`) en werkt alles zoals vóór #367.
BASKET_ECOMMERCE = "ECOMMERCE"
BASKET_AMEND = "AMENDORDER"
_BASKET_KIND = "        type\n        orderId\n"
_ACTIVE_BASKET_BODY = (
    "        calculation { totals { totalToPay { amount currency } } }\n      }\n    }\n    ... on BasketError { reason errorMessage }\n  }\n}"
)
ACTIVE_BASKET_QUERY = (
    "query ActiveBasket {\n  activeBasket {\n    __typename\n    ... on ActiveBasketResult {\n      basket {\n"
    "        id\n        totalProductCount\n" + _BASKET_LINES + _ACTIVE_BASKET_BODY
)
ACTIVE_BASKET_QUERIES = (
    "query ActiveBasket {\n  activeBasket {\n    __typename\n    ... on ActiveBasketResult {\n      basket {\n"
    "        id\n" + _BASKET_KIND + "        totalProductCount\n" + _BASKET_LINES + _ACTIVE_BASKET_BODY,
    ACTIVE_BASKET_QUERY,
)
ADD_LINES_MUTATION = (
    "mutation BasketPageAddBasketItems($input: AddBasketLinesInput!) {\n  addBasketLines(input: $input) {\n"
    "    __typename\n    ... on Basket {\n      id\n      totalProductCount\n" + _BASKET_LINES + "    }\n  }\n}"
)
ADD_LINES_MUTATIONS = (
    "mutation BasketPageAddBasketItems($input: AddBasketLinesInput!) {\n  addBasketLines(input: $input) {\n"
    "    __typename\n    ... on Basket {\n      id\n" + _BASKET_KIND + "      totalProductCount\n" + _BASKET_LINES + "    }\n  }\n}",
    ADD_LINES_MUTATION,
)
# De foutvariant van addBasketLines heet in Jumbo's schema niet `BasketError` (dat geeft een validatiefout,
# bevestigd met de verkenner op een echte server). We kennen de naam niet, dus selecteren we alleen
# `__typename` en melden die bij een fout; `jumbo_explore.py` toont hem.
_EMPTY_BASKET_REASONS = ("NOT_FOUND", "NO_ACTIVE", "EMPTY", "NO_BASKET")


class JumboBasketError(ValueError):
    """Een aanpassing of het juiste mandje lukte niet, met een tekst van onszelf (de app toont hem, zie `store_error`).

    Een ValueError en geen RuntimeError: `add_to_cart` probeert hem niet per product opnieuw, want dat zou nog meer
    producten in het verkeerde mandje zetten.
    """


def _order_number(value: Any) -> str | None:
    """Een bestelnummer als tekst. Jumbo geeft het soms als getal (`1234567890.0`, het schema zegt `Float`)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    text = str(value).strip()
    return text if _ORDER_ID_RE.match(text) else None


def _basket_kind(basket: Any) -> tuple[str | None, str | None]:
    """(soort mandje, bestelnummer) uit een mandje van Jumbo; het nummer alleen bij een aanpasmandje."""
    basket = basket if isinstance(basket, dict) else {}
    kind = str(basket.get("type") or "").strip().upper() or None
    return kind, _order_number(basket.get("orderId")) if kind == BASKET_AMEND else None


def _line_quantity(raw: Any) -> int | float:
    """Het aantal op een regel. Gewichtsartikelen (SKU's op `KGR`) geeft Jumbo als kommagetal (`10.0`): dat is geen 1."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return 1
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else round(raw, 3)
    return raw


def basket_summary(basket: Any, total: Any = None) -> dict[str, Any]:
    basket = basket if isinstance(basket, dict) else {}
    items = []
    for line in basket.get("lines") or []:
        if not isinstance(line, dict):
            continue
        details = line.get("details") if isinstance(line.get("details"), dict) else {}
        price = details.get("price") if isinstance(details.get("price"), dict) else {}
        unit = price.get("promoPrice") if isinstance(price.get("promoPrice"), (int, float)) else price.get("price")
        quantity = _line_quantity(line.get("quantity"))
        items.append(
            {
                "id": line.get("sku"),
                "title": details.get("title"),
                "quantity": quantity,
                "price": _euros(unit * quantity) if isinstance(unit, (int, float)) else None,
            }
        )
    kind, order = _basket_kind(basket)
    return {
        "items": items,
        "totalCount": basket.get("totalProductCount"),
        "totalPrice": _euros(total) if isinstance(total, (int, float)) else None,
        # Het soort mandje (`ECOMMERCE` of `AMENDORDER`, None als Jumbo het niet zegt) en de bestelling die je aanpast.
        "basketType": kind,
        "amendOrderId": order,
    }


def _wrong_basket(kind: str | None, order: str | None, wanted: str, wanted_order: str | None) -> JumboBasketError:
    if wanted == BASKET_AMEND:
        return JumboBasketError(
            tr(
                f"Jumbo zette de producten niet in je aanpassing van bestelling {wanted_order}, maar in een ander mandje "
                f"({kind or 'onbekend'}{' ' + order if order else ''}). Kijk in je mandje op jumbo.com.",
                f"Jumbo did not put the products in your change to order {wanted_order} but in another basket "
                f"({kind or 'unknown'}{' ' + order if order else ''}). Check your basket on jumbo.com.",
            )
        )
    where = (
        tr(f"het mandje van bestelling {order}", f"the basket of order {order}")
        if order
        else tr(f"een ander mandje ({kind})", f"another basket ({kind})")
    )
    return JumboBasketError(
        tr(
            f"Jumbo zette de producten in {where} in plaats van in je gewone mandje. Kijk in je mandje op jumbo.com.",
            f"Jumbo put the products in {where} instead of your regular basket. Check your basket on jumbo.com.",
        )
    )


def _added_basket(data: dict[str, Any], wanted: str = BASKET_ECOMMERCE, wanted_order: str | None = None) -> dict[str, Any]:
    """Het mandje na `addBasketLines`. Jumbo meldt fouten als gewoon antwoord (HTTP 200) met een andere typenaam.

    Zegt Jumbo in welk mandje de producten kwamen (`type`, `orderId`), dan moet dat het gevraagde zijn.
    """
    value = data.get("addBasketLines") or {}
    typename = value.get("__typename")
    if typename != "Basket":
        raise RuntimeError(
            tr(
                f"Jumbo weigerde het toevoegen aan het mandje ({typename or 'geen antwoord'}).",
                f"Jumbo refused to add to the basket ({typename or 'no answer'}).",
            )
        )
    kind, order = _basket_kind(value)
    if kind and (kind != wanted or (wanted == BASKET_AMEND and order != wanted_order)):
        raise _wrong_basket(kind, order, wanted, wanted_order)
    return value


async def _active_basket() -> dict[str, Any] | None:
    """Het actieve mandje zoals Jumbo het geeft, of None als er geen is."""
    data = await _graphql_variants("ActiveBasket", ACTIVE_BASKET_QUERIES, None, BASKET_CLIENT)
    value = data.get("activeBasket") or {}
    if value.get("__typename") == "BasketError":
        reason = str(value.get("reason") or "").upper()
        if any(word in reason for word in _EMPTY_BASKET_REASONS):
            return None
        raise RuntimeError(f"{value.get('reason')}: {value.get('errorMessage') or ''}".strip(": "))
    basket = value.get("basket")
    return basket if isinstance(basket, dict) else {}


async def get_cart() -> dict[str, Any]:
    """Het actieve mandje: het gewone, of het aanpasmandje van een open bestelling (`basketType`, `amendOrderId`)."""
    basket = await _active_basket()
    if basket is None:
        return basket_summary({})
    amount = (((basket.get("calculation") or {}).get("totals") or {}).get("totalToPay") or {}).get("amount")
    return basket_summary(basket, amount)


async def _basket_target() -> tuple[str, str | None]:
    """In welk mandje nieuwe producten horen: het gewone, of dat van de bestelling die je aanpast (`(type, bestelnummer)`).

    Lukt het vragen niet om een andere reden dan de koppeling of een blokkade, dan het gewone mandje, zoals vóór #367.
    """
    try:
        basket = await _active_basket()
    except (JumboAuthError, JumboBlocked):
        raise
    except RuntimeError:
        return BASKET_ECOMMERCE, None
    kind, order = _basket_kind(basket)
    return (BASKET_AMEND, order) if kind == BASKET_AMEND and order else (BASKET_ECOMMERCE, None)


async def _add_lines(lines: list[dict[str, Any]], kind: str = BASKET_ECOMMERCE, order: str | None = None) -> Any:
    data = await _graphql_variants("BasketPageAddBasketItems", ADD_LINES_MUTATIONS, {"input": {"lines": lines, "type": kind}}, BASKET_CLIENT)
    return _added_basket(data, kind, order)


async def add_to_cart(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Zet producten in het actieve Jumbo-mandje. Plaatst nooit een bestelling.

    Loopt er een aanpassing van een open bestelling, dan gaan de producten naar die bestelling (`AMENDORDER`); opslaan
    doe je zelf op jumbo.com. Eerst alles in één verzoek. Weigert Jumbo dat, dan proberen we elk product apart, zodat één
    afgekeurd product de rest niet tegenhoudt en we kunnen melden welke ontbreken.
    """
    lines = []
    for item in items:
        sku = str(item.get("productId") or "").strip()
        if sku:
            lines.append({"sku": sku, "quantity": normalize_quantity(item.get("quantity"))})
    added: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    basket: Any = None
    if not lines:
        return {"added": added, "failed": failed, "cart": None}
    kind, order = await _basket_target()
    try:
        basket = await _add_lines(lines, kind, order)
        added = [{"productId": line["sku"], "quantity": line["quantity"]} for line in lines]
    except JumboAuthError:
        raise
    except RuntimeError as batch_error:
        if len(lines) == 1:
            failed = [{"productId": lines[0]["sku"], "error": str(batch_error)}]
        else:
            for line in lines:
                try:
                    basket = await _add_lines([line], kind, order)
                    added.append({"productId": line["sku"], "quantity": line["quantity"]})
                except JumboAuthError:
                    raise
                except RuntimeError as exc:
                    failed.append({"productId": line["sku"], "error": str(exc)})
    cart = basket_summary(basket) if basket else None
    if cart is not None and kind == BASKET_AMEND:
        # Het antwoord kan zonder `type` komen (oudere variant): we weten zelf naar welke bestelling het ging.
        cart.update(basketType=BASKET_AMEND, amendOrderId=order)
    return {"added": added, "failed": failed, "cart": cart, "amendOrderId": order}


# --- boodschappenlijstje --------------------------------------------------------------------------
# Jumbo heeft één lijstje met vrije tekst (`term`) en per regel een optionele SKU. Zoals bij het mandje
# kennen we de namen van de foutvarianten niet zeker (`addBasketLines` bleek anders te heten dan gedacht),
# dus elke query heeft een variant zonder foutfragment om op terug te vallen; een fout meldt de typenaam.

LOYALTY_CLIENT = "JUMBO_WEB-loyalty"
_ITEM_FIELDS = "id term sku completed"
_LIST_ERROR = "    ... on ShoppingListError { reason errorMessage }\n"
GET_LIST_QUERIES = tuple(
    f"query GetShoppingList {{\n  shoppingList {{\n    __typename\n    ... on ShoppingList {{ isActive items {{ {_ITEM_FIELDS} }} }}\n{error}  }}\n}}"
    for error in (_LIST_ERROR, "")
)
EDIT_LIST_QUERIES = tuple(
    "mutation EditShoppingListItems($input: EditShoppingListItemsInput!) {\n  editShoppingListItems(input: $input) {\n"
    f"    __typename\n    ... on EditShoppingListItemsResult {{ items {{ {_ITEM_FIELDS} }} }}\n{error}  }}\n}}"
    for error in (_LIST_ERROR, "")
)
TOGGLE_LIST_QUERIES = tuple(
    "mutation toggleShoppingList($input: ToggleShoppingListInput!) {\n  toggleShoppingList(input: $input) {\n"
    f"    __typename\n    ... on ShoppingListState {{ isActive }}\n{error}  }}\n}}"
    for error in (_LIST_ERROR, "")
)
MAX_LIST_PRODUCTS = 30  # zoveel producten per synchronisatie ophalen voor titel en prijs

_working_variant: dict[str, int] = {}


@connector_status.observe("jumbo", "api", authenticated=True, auth_errors=(JumboAuthError,))
async def _graphql_variants(operation: str, queries: tuple[str, ...], variables: dict[str, Any] | None, client: str) -> dict[str, Any]:
    """Probeer de varianten van een query na elkaar; onthoud welke werkte (Jumbo's schema is niet gedocumenteerd)."""
    last: Exception | None = None
    for step in range(_working_variant.get(operation, 0), len(queries)):
        try:
            data = await _graphql(queries[step], variables, operation, client)
        except JumboSchemaError as exc:
            last = exc
            continue
        _working_variant[operation] = step
        return data
    raise RuntimeError(str(last))


def _expect(data: dict[str, Any], field: str, typename: str, what: str) -> dict[str, Any]:
    value = data.get(field) or {}
    if value.get("__typename") != typename:
        raise RuntimeError(
            tr(
                f"Jumbo gaf bij {what} een onverwacht antwoord ({value.get('__typename') or 'geen antwoord'}).",
                f"Jumbo gave an unexpected answer to {what} ({value.get('__typename') or 'no answer'}).",
            )
        )
    return value


def _list_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not str(raw.get("term") or raw.get("sku") or "").strip():
        return None
    return {
        "id": str(raw["id"]) if raw.get("id") else None,
        "term": str(raw.get("term") or "").strip(),
        "sku": str(raw["sku"]) if raw.get("sku") else None,
        "completed": bool(raw.get("completed")),
    }


async def get_shopping_list() -> dict[str, Any]:
    """Het Jumbo-lijstje: `{active, items:[{id, term, sku, completed}]}`."""
    data = await _graphql_variants("GetShoppingList", GET_LIST_QUERIES, None, LOYALTY_CLIENT)
    value = _expect(data, "shoppingList", "ShoppingList", "het lijstje")
    items = [item for item in (_list_item(raw) for raw in value.get("items") or []) if item]
    return {"active": value.get("isActive") is not False, "items": items}


async def _ensure_list_active() -> None:
    """Een lijstje dat in de app uit staat, zetten we aan voordat we er iets op zetten (zoals jumbo-mcp)."""
    data = await _graphql_variants("toggleShoppingList", TOGGLE_LIST_QUERIES, {"input": {"active": True}}, LOYALTY_CLIENT)
    _expect(data, "toggleShoppingList", "ShoppingListState", "het aanzetten van het lijstje")


async def add_to_shopping_list(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Zet regels op het Jumbo-lijstje. `items`: `[{term, sku?}]`; wat er al op staat slaan we over.

    Plaatst nooit een bestelling en haalt niets van het lijstje.
    """
    current = await get_shopping_list()
    on_list = {item["term"].casefold() for item in current["items"] if not item["completed"]}
    lines: list[dict[str, Any]] = []
    skipped: list[str] = []
    for item in items:
        term = " ".join(str(item.get("term") or "").split())
        if not term:
            continue
        if term.casefold() in on_list:
            skipped.append(term)
            continue
        on_list.add(term.casefold())
        line: dict[str, Any] = {"term": term, "completed": False}
        if item.get("sku"):
            line["sku"] = str(item["sku"])
        lines.append(line)
    if lines:
        if not current["active"]:
            await _ensure_list_active()
        data = await _graphql_variants("EditShoppingListItems", EDIT_LIST_QUERIES, {"input": {"items": lines}}, LOYALTY_CLIENT)
        _expect(data, "editShoppingListItems", "EditShoppingListItemsResult", "het toevoegen aan het lijstje")
    return {"added": [line["term"] for line in lines], "skipped": skipped}


PRODUCT_EXTRA_FIELDS = ("link subtitle image", "link subtitle", "link", "")


async def get_product(sku: str) -> dict[str, Any] | None:
    """Titel, prijs en link van een product op SKU, in dezelfde vorm als `search_products`."""
    last: Exception | None = None
    for extra in PRODUCT_EXTRA_FIELDS:
        query = (
            "query ProductDetail($sku: String!) {\n  product(sku: $sku) {\n    title\n    sku\n"
            f"    price {{ price promoPrice }}\n    {extra}\n  }}\n}}"
        )
        try:
            data = await _graphql(query, {"sku": str(sku)}, "ProductDetail")
        except JumboSchemaError as exc:
            last = exc
            continue
        raw = data.get("product")
        return _product(raw) if isinstance(raw, dict) else None
    raise RuntimeError(str(last))


# --- eigen lijstjes en favorieten ("Mijn lijstjes") --------------------------------------------------
# De website vraagt deze lijstjes met opgeslagen queries (Apollo persisted queries): alleen een hash en de
# variabelen, geen querytekst. Dezelfde aanvraag sturen wij opnieuw. De hashes horen bij een versie van
# jumbo.com; verandert Jumbo ze, dan meldt de verkenner `PersistedQueryNotFound`. Verversen: open op
# jumbo.com Mijn lijstjes met het tabblad Netwerk (filter `graphql`), kopieer de `sha256Hash` van
# `GetCustomerProductLists` en `GetProductList` uit de aanvraag en zet ze hieronder. Zo ook voor de
# bestellingen (Mijn bestellingen): `OnlineOrdersAndStoreReceipts`.
PERSISTED_QUERIES = {
    "GetCustomerProductLists": "6f99c573278cea7151eb4b422b698cb14e5c0e19632e647a582bfa81f7b5f86c",
    "GetProductList": "2bbb5daa2373f8d00c5029298df31cef6529a89fe68babb7239654d668556e36",
    "OnlineOrdersAndStoreReceipts": "89b3f60a39a37eeed32055fd531a32925e504c566d190e0ca06b8efecd0bccdf",
    # Recepten (jumbo.com/recepten): je favoriete recepten, zoeken, één recept en recepten op id.
    "getRecipeLists": "855078174946522c415ad4e83706f30a5d48c8458885956dcd0db7a2e666ef56",
    "getRecipesListers": "00435d1bce6b5ea2104effb39acc45785a7af43880729d098bd7da99c596021e",
    "getRecipe": "6726ea8758d025225b93db5f464f3e292d18982b1f43d4b6eeec09c081485b41",
    "getRecipesByIds": "daae32449ff23a883e7eded6efdf1d47f29a172af8e538ec2ab05710f9d06da2",
    "FavoriteRecipes": "66516d14849720eac6d873da34dffe7cbd055ed42b8adeda8b31b8b79d5cebf6",  # de lijst Favorieten, per pagina
    "getRecipeListById": "ce93016895c6c68fb4c70ee182a773b7e3402a4f14a61f5e0c5bbb8019b97587",  # een eigen receptenlijst, per pagina
}
# Welke clientnaam en welk transport de router voor deze queries wil is niet bekend; we proberen ze na
# elkaar en onthouden wat werkte (de verkenner meldt het).
LIST_CLIENTS = ("JUMBO_WEB-lists", "JUMBO_WEB-loyalty", "JUMBO_WEB-basket", "JUMBO_WEB-orders", "JUMBO_WEB", "JUMBO_WEB-recipes")
LIST_TRANSPORTS = ("POST", "GET")
LIST_PAGE_SIZE = 25
MAX_LIST_PAGES = 10
_persisted_route: dict[str, tuple[str, str]] = {}
_LIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@connector_status.observe("jumbo", "api", authenticated=True, auth_errors=(JumboAuthError,))
async def _persisted_query(operation: str, variables: dict[str, Any]) -> dict[str, Any]:
    extensions = {"persistedQuery": {"version": 1, "sha256Hash": PERSISTED_QUERIES[operation]}}
    known = _persisted_route.get(operation)
    ladder = [(method, client) for client in LIST_CLIENTS for method in LIST_TRANSPORTS]
    attempts = ([known] if known else []) + [route for route in ladder if route != known]
    last: Exception | None = None
    not_found = False
    for method, client in attempts:
        try:
            data = await _graphql(None, variables, operation, client, extensions, method)
        except JumboAuthError:
            raise  # de koppeling zelf is stuk: een andere clientnaam helpt niet
        except JumboBlocked as exc:
            if exc.refused:
                raise  # Jumbo weert ons (403 of 429): elke andere combinatie is nog een verzoek dat geweigerd wordt
            last = exc
            continue
        except JumboPersistedQueryError as exc:
            last, not_found = exc, True
            continue
        except RuntimeError as exc:
            last = exc
            continue
        _persisted_route[operation] = (method, client)
        return data
    _persisted_route.pop(operation, None)
    if not_found:
        raise JumboPersistedQueryError("PersistedQueryNotFound")
    raise RuntimeError(str(last))


async def get_product_lists() -> list[dict[str, Any]]:
    """Je eigen lijstjes en Favorieten: `[{id, name, kind, itemCount, description}]`."""
    data = await _persisted_query(
        "GetCustomerProductLists",
        {"listItemPagination": {"offset": 0, "limit": 4}, "listPagination": {"offset": 0, "limit": LIST_PAGE_SIZE}},
    )
    lists: list[dict[str, Any]] = []
    for kind, key in (("own", "customerLists"), ("favorites", "favouriteLists")):
        for raw in (data.get(key) or {}).get("items") or []:
            if not isinstance(raw, dict) or not raw.get("id") or not raw.get("title"):
                continue
            count = raw.get("productsCount")
            lists.append(
                {
                    "id": str(raw["id"]),
                    "name": str(raw["title"]),
                    "kind": kind,
                    "itemCount": count if isinstance(count, int) else 0,
                    "description": raw.get("description") or None,
                }
            )
    return lists


def _product_list_item(raw: Any) -> dict[str, Any] | None:
    product = raw.get("product") if isinstance(raw, dict) and isinstance(raw.get("product"), dict) else None
    sku = str((raw or {}).get("sku") or (product or {}).get("sku") or "") if product else ""
    title = str((product or {}).get("title") or "").strip()
    if not sku or not title:
        return None
    price = product.get("price") if isinstance(product.get("price"), dict) else {}
    promo = price.get("promoPrice")
    cents = promo if isinstance(promo, (int, float)) else price.get("price")
    link = product.get("link")
    amount = (raw.get("quantity") or {}).get("amount") if isinstance(raw.get("quantity"), dict) else None
    try:
        quantity = min(99, max(1, int(round(float(amount)))))
    except (TypeError, ValueError, OverflowError):
        quantity = 1
    return {
        "id": str(raw["id"]) if raw.get("id") else None,
        "sku": sku,
        "term": title,
        "quantity": quantity,
        "product": {
            "id": sku,
            "title": title,
            "brand": product.get("brand") or None,
            "unitSize": product.get("subtitle") or None,
            "price": _euros(cents),
            "image": _image(product.get("image")),
            "isBonus": bool(product.get("promotions")) or isinstance(promo, (int, float)),
            "url": f"{SITE_URL}{link}" if isinstance(link, str) and link.startswith("/") else None,
            "available": (product.get("availability") or {}).get("isAvailable") is not False,
        },
    }


async def get_product_list(list_id: str) -> dict[str, Any]:
    """Alle producten van één lijstje (in pagina's van 25), in dezelfde vorm als een AH-lijstje."""
    list_id = str(list_id or "").strip()
    if not _LIST_ID_RE.match(list_id):
        raise ValueError(tr("Onbekend lijstje", "Unknown list"))
    reference = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    items: list[dict[str, Any]] = []
    name = ""
    offset = 0
    for _ in range(MAX_LIST_PAGES):
        data = await _persisted_query(
            "GetProductList",
            {
                "includeThumbnail": False,
                "includeAuthor": True,
                "includeDelistedItems": False,
                "listId": list_id,
                "listItemsPagination": {"offset": offset, "limit": LIST_PAGE_SIZE},
                "referenceDate": reference,
            },
        )
        value = data.get("productListV2")
        if not isinstance(value, dict):
            raise RuntimeError(tr("Jumbo gaf dit lijstje niet terug", "Jumbo did not return this list"))
        name = str(value.get("title") or name)
        raw_items = value.get("items") or []
        items += [item for item in (_product_list_item(raw) for raw in raw_items) if item]
        offset += len(raw_items)
        total = value.get("productsCount")
        if not raw_items or not isinstance(total, int) or offset >= total:
            break
    return {"id": list_id, "name": name, "items": items}


# --- bestellingen ("Mijn bestellingen") -----------------------------------------------------------------
# De lijst met bestellingen (en winkelbonnen) vraagt de website met de opgeslagen query
# `OnlineOrdersAndStoreReceipts`. Voor de producten van één bestelling kennen we de opgeslagen query nog
# niet; daarvoor probeert `get_order` gewone queries met de veldnamen uit het antwoord van de website.
# Jumbo zelf meldde dat `order(orderId: …)` een `Float!` verwacht (het nummer gaat als getal mee).
ORDER_PAGE_SIZE = 10
MAX_ORDER_PAGES = 30
ORDER_DETAIL_ARGUMENTS = tuple((name, kind) for kind in ("Float!", "Long!", "Int!", "String!", "ID!") for name in ("orderId", "id"))
_ORDER_DETAIL_FIELDS = """
    orderId
    deliveryDate
    fulfilmentType
    paymentMethod
    fulfilmentData { startTime endTime }
    progress { status }
    items {
      sku
      quantity
      pickedQuantity
      linePriceExDiscount { amount }
      linePriceIncDiscount { amount }
      promotions { description }
      details { title subtitle brand image category }
    }
    calculatedTotals { totalToPay { amount } }
"""
_working_order_detail: list[int] = []
_ORDER_ID_RE = re.compile(r"^[0-9]{1,20}$")
_CANCELLED_STATES = {"CANCELLED", "CANCELED"}


def _amount(raw: Any) -> float | None:
    """Bedragen als `{amount: "113.86"}` (euro, als tekst) naar een getal."""
    value = raw.get("amount") if isinstance(raw, dict) else raw
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _order_header(raw: Any) -> dict[str, Any] | None:
    """Een bestelling uit de lijst. Adres, klant- en reserveringsnummer bewaren we bewust niet."""
    if not isinstance(raw, dict) or not str(raw.get("orderId") or "").strip():
        return None
    status = str(raw.get("status") or "")
    return {
        "id": str(raw["orderId"]).strip(),
        "state": status or None,
        "shoppingType": raw.get("fulfilmentType") or None,
        "total": _amount(raw.get("totalToPay")),
        "deliveryDate": raw.get("deliveryDate") or raw.get("creationTime") or None,
        "cancelled": status.upper() in _CANCELLED_STATES,
    }


def _orders_variables(page: int, category: str) -> dict[str, Any]:
    """De variabelen van `OnlineOrdersAndStoreReceipts` zoals de website ze stuurt; `category` is `CLOSED` of `OPEN`."""
    return {
        "ordersInput": {
            "offset": page * ORDER_PAGE_SIZE,
            "limit": ORDER_PAGE_SIZE,
            "direction": "DESC",
            "sortBy": "DELIVERY_DATE",
            "statusCategory": category,
        },
        "page": page,
        "pageSize": ORDER_PAGE_SIZE,
    }


def _online_orders(data: dict[str, Any]) -> dict[str, Any]:
    online = data.get("onlineOrders")
    if not isinstance(online, dict):
        raise RuntimeError(tr("Jumbo gaf de bestellingen niet terug", "Jumbo did not return the orders"))
    return online


async def get_open_orders() -> list[dict[str, Any]]:
    """De open bestellingen: geplaatst, nog niet bezorgd en (meestal) nog aan te passen. Live gevraagd, nooit bewaard.

    Dezelfde opgeslagen query als de afgeronde bestellingen, met `statusCategory: "OPEN"` (#367). Eén pagina van 10 is genoeg.
    `[{id, state, shoppingType, total, deliveryDate, cancelled}]`, de eerstvolgende eerst; geannuleerde laten we weg.
    """
    online = _online_orders(await _persisted_query("OnlineOrdersAndStoreReceipts", _orders_variables(0, "OPEN")))
    orders = [order for order in (_order_header(raw) for raw in online.get("orders") or []) if order and not order["cancelled"]]
    return sorted(orders, key=lambda order: str(order["deliveryDate"] or "~"))


async def get_orders() -> dict[str, Any]:
    """Alle afgeronde bestellingen (nieuwste eerst, per 10) en het aantal winkelbonnen dat Jumbo kent.

    `{orders: [{id, state, shoppingType, total, deliveryDate, cancelled}], storeReceipts: int}`.
    """
    orders: list[dict[str, Any]] = []
    receipts = 0
    for page in range(MAX_ORDER_PAGES):
        data = await _persisted_query("OnlineOrdersAndStoreReceipts", _orders_variables(page, "CLOSED"))
        online = _online_orders(data)
        batch = online.get("orders") or []
        orders += [order for order in (_order_header(raw) for raw in batch) if order]
        stored = data.get("storeReceipts")
        if isinstance(stored, dict) and isinstance(stored.get("totalResults"), int):
            receipts = stored["totalResults"]
        total_pages = online.get("totalPages")
        if not batch or online.get("hasNext") is False or (isinstance(total_pages, int) and page + 1 >= total_pages):
            break
    return {"orders": orders, "storeReceipts": receipts}


def _order_line(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw.get("sku"):
        return None
    sku = str(raw["sku"])
    details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
    brand = details.get("brand") or None
    title = str(details.get("title") or "").strip()
    if not title or title == "__MISSING_PRODUCT__":  # Jumbo kent dit product niet meer: merk en SKU zijn het enige wat we weten
        title = f"{brand} ({sku})" if brand else sku
    picked = raw.get("pickedQuantity")
    quantity = picked if isinstance(picked, (int, float)) else raw.get("quantity")
    try:
        quantity = max(0, int(round(float(quantity))))
    except (TypeError, ValueError, OverflowError):
        quantity = 1
    paid = _amount(raw.get("linePriceIncDiscount"))
    before = _amount(raw.get("linePriceExDiscount"))
    bonus = bool(raw.get("promotions")) or (paid is not None and before is not None and paid < before)
    return {
        "productId": sku,
        "title": title,
        "brand": brand,
        "unitSize": details.get("subtitle") or None,
        "quantity": quantity,
        "amount": paid,
        "price": round(paid / quantity, 2) if paid is not None and quantity else None,
        "priceBeforeBonus": round(before / quantity, 2) if bonus and before is not None and quantity else None,
        "bonus": bonus,
        "taxonomy": details.get("category") or None,
        "image": _image(details.get("image")),
    }


def parse_order(raw: Any) -> dict[str, Any]:
    """Eén bestelling met zijn producten. Afleveradres en winkeladres worden niet meegenomen."""
    if not isinstance(raw, dict):
        raise RuntimeError(tr("Jumbo gaf deze bestelling niet terug", "Jumbo did not return this order"))
    slot = raw.get("fulfilmentData") if isinstance(raw.get("fulfilmentData"), dict) else {}
    progress = raw.get("progress") if isinstance(raw.get("progress"), dict) else {}
    totals = raw.get("calculatedTotals") if isinstance(raw.get("calculatedTotals"), dict) else {}
    return {
        "id": str(raw.get("orderId") or ""),
        "state": progress.get("status") or None,
        "shoppingType": raw.get("fulfilmentType") or None,
        "method": raw.get("paymentMethod") or None,
        "total": _amount(totals.get("totalToPay")),
        "deliveryDate": raw.get("deliveryDate") or None,
        "slotStart": slot.get("startTime") or None,
        "slotEnd": slot.get("endTime") or None,
        "items": [line for line in (_order_line(item) for item in raw.get("items") or []) if line],
    }


class JumboOrderDetailError(JumboSchemaError):
    """Jumbo weigerde elke variant van de aanvraag voor de producten van een bestelling."""


def _scrub(text: str, limit: int = 160) -> str:
    """Een foutmelding van Jumbo voor in een melding: korter, zonder lange cijferreeksen of id's (bestelnummers, klant-id)."""
    text = re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", "<id>", " ".join(str(text).split()))
    return re.sub(r"\d{6,}", "<nr>", text)[:limit]


async def get_order(order_id: str) -> dict[str, Any]:
    """De producten van één bestelling (gewone query; de werkende variant onthouden we)."""
    order_id = str(order_id or "").strip()
    if not _ORDER_ID_RE.match(order_id):
        raise ValueError(tr("Onbekende bestelling", "Unknown order"))
    causes: list[str] = []
    start = _working_order_detail[0] if _working_order_detail else 0
    for step in list(range(start, len(ORDER_DETAIL_ARGUMENTS))) + list(range(start)):
        name, kind = ORDER_DETAIL_ARGUMENTS[step]
        query = f"query GetOrder($orderId: {kind}) {{\n  order({name}: $orderId) {{{_ORDER_DETAIL_FIELDS}  }}\n}}"
        value: Any = int(order_id) if kind in ("Float!", "Long!", "Int!") else order_id
        try:
            data = await _graphql(query, {"orderId": value}, "GetOrder", "JUMBO_WEB-orders")
        except JumboAuthError:
            raise
        except RuntimeError as exc:  # onbekend veld of type: de volgende variant proberen
            cause = _scrub(str(exc))
            if cause not in causes:
                causes.append(cause)
            continue
        _working_order_detail[:] = [step]
        order = parse_order(data.get("order"))
        order["id"] = order["id"] or order_id
        return order
    raise JumboOrderDetailError(f"{len(ORDER_DETAIL_ARGUMENTS)} varianten geweigerd: " + " | ".join(causes[:3]))


# --- een open bestelling aanpassen (#367) -------------------------------------------------------------
# Zoals de knop "Aanpassen" op jumbo.com: `createAmendOrderBasket` laadt een open bestelling in het aanpasmandje. Daarna zet
# `add_to_cart` producten in die bestelling. Opslaan (`saveAmendOrderBasket`) en de wijziging weggooien (`emptyBasket` met
# `AMENDORDER`) doet de gebruiker bewust zelf op jumbo.com, net zoals je elders zelf afrondt bij de winkel; die mutaties sturen
# we niet. Een bezorgmoment reserveren en een bestelling plaatsen (`orderCreate`) doet MealieShopper ook niet.
_AMEND_ERROR = "    ... on Error { reason }\n"
CREATE_AMEND_MUTATIONS = tuple(
    "mutation CreateBasket($input: AmendOrderInput!) {\n  createAmendOrderBasket(input: $input) {\n    __typename\n"
    f"    ... on Basket {{ id type orderId totalProductCount }}\n{error}  }}\n}}"
    for error in (_AMEND_ERROR, "")
)


def _reason(value: Any) -> str:
    """De foutcode van Jumbo (een opsomming zoals `ORDER_NOT_AMENDABLE`), zonder iets anders dat erachter kan staan."""
    found = re.match(r"[A-Z0-9_]+", str(value or "").strip().upper())
    return found.group(0)[:60] if found else ""


async def start_amend(order_id: str) -> dict[str, Any]:
    """Begin met het aanpassen van een open bestelling; geeft het aanpasmandje (in de vorm van `get_cart`).

    Past je die bestelling al aan, dan verandert er niets. Loopt er een aanpassing van een andere bestelling, of staat deze
    bestelling niet (meer) open, dan weigeren we met een uitleg. De bestelling zelf verandert pas als je op jumbo.com opslaat.
    """
    order_id = str(order_id or "").strip()
    if not _ORDER_ID_RE.match(order_id):
        raise ValueError(tr("Onbekende bestelling", "Unknown order"))
    _, active_order = _basket_kind(await _active_basket())
    if active_order == order_id:
        return await get_cart()
    if active_order:
        raise JumboBasketError(
            tr(
                f"Je past bestelling {active_order} al aan. Sla die eerst op, of laat hem zo, op jumbo.com.",
                f"You are already changing order {active_order}. Save it, or leave it as it is, on jumbo.com first.",
            )
        )
    if order_id not in {order["id"] for order in await get_open_orders()}:
        raise JumboBasketError(
            tr(
                "Deze bestelling staat niet (meer) open bij Jumbo en is niet aan te passen.",
                "This order is not (or no longer) open at Jumbo and cannot be changed.",
            )
        )
    data = await _graphql_variants(
        "CreateBasket", CREATE_AMEND_MUTATIONS, {"input": {"orderId": int(order_id), "includeEcommerceBasket": False}}, BASKET_CLIENT
    )
    value = data.get("createAmendOrderBasket") or {}
    if value.get("__typename") != "Basket":
        cause = _reason(value.get("reason")) or value.get("__typename") or tr("geen antwoord", "no answer")
        raise JumboBasketError(
            tr(f"Jumbo laat deze bestelling nu niet aanpassen ({cause}).", f"Jumbo does not let you change this order right now ({cause}).")
        )
    kind, order = _basket_kind(value)
    if kind != BASKET_AMEND or order != order_id:
        raise JumboBasketError(
            tr(
                f"Jumbo opende een ander mandje ({kind or 'onbekend'}) dan de aanpassing van bestelling {order_id}. Kijk op jumbo.com.",
                f"Jumbo opened another basket ({kind or 'unknown'}) than the change to order {order_id}. Check jumbo.com.",
            )
        )
    return await get_cart()
