"""Crisp: onofficiële app-API, op dezelfde manier gebruikt als de Crisp-app zelf.

Crisp heeft geen officiële API en geen webshop: bestellen gaat alleen in de app. Inloggen en de headers volgen het
open-source project `home-assistant-crisp` (NLthijs48, MIT). De routes voor zoeken, producten, recepten en het
mandje komen uit de broncode die in de openbare Android-app zit (zie docs/onderzoek-crisp.md). Ze kunnen zonder bericht
veranderen; `explore` laat dan zien welke velden de antwoorden nu hebben.

Inloggen gaat met een code per mail. We maken zelf een apparaat-id (`client_id`), zoals de app dat doet; Crisp koppelt
het account daaraan zodra de code klopt. Er is geen wachtwoord en het id verloopt niet. We bewaren het versleuteld.

`add_to_cart` schrijft direct in het echte mandje van Crisp. Er wordt nooit een bestelling geplaatst: de gebruiker
rondt dat zelf af in de app.
"""

from __future__ import annotations

import json
import re
import secrets
import string
import time
from typing import Any
from urllib.parse import quote

import httpx

from . import about, auth, connector_status, deals, http_client
from .i18n import tr
from .packs import MAX_CART_QUANTITY, assess_packs, normalize_quantity

API = "https://crispapp.nl/v1"
ORIGIN = "https://crispapp.nl"
HOST = "crispapp.nl"
# Zoals home-assistant-crisp: de app-versie van oktober 2026. Crisp kan een oude versie op den duur weigeren.
AGENT = "crisp/app/android/667"
COUNTRIES = ("nl", "be")
TIMEOUT = 30
PENDING_TTL_SECONDS = 900  # zo lang blijft een login die op de code uit de mail wacht geldig
CLIENT_ID_LENGTH = 20  # zelfde lengte en tekens als de app
CLIENT_ID_CHARS = string.ascii_letters + string.digits
SEARCH_LIMIT = 10  # zoveel vraagt de app per zoekopdracht
RECIPE_SEARCH_LIMIT = 30
SOURCE_URL = "https://crisp.nl/"
FROM = {"screenName": "MealieShopper"}  # waar een wijziging in het mandje vandaan komt (de app geeft hier haar scherm)
# Foto's zijn blobs op dezelfde host als de API: `https://crispapp.nl/blob/<id>?thumb=<maat>`. De app vraagt altijd een
# `thumb` (een macht van 2 tot 1024, daarboven een veelvoud van 512), anders komt het volledige origineel.
BLOB_PATH = "/blob/"
THUMB = 512  # kaarten en lijsten
THUMB_LARGE = 1024  # het receptdetail en de foto in het groot in de controlelijst

CLIENT_SECRET = "CRISP_CLIENT_ID"
COUNTRY_SECRET = "CRISP_COUNTRY"
PENDING_SECRET = "CRISP_PENDING_LOGIN"

_ID = re.compile(r"^\d{1,12}$")
_MARKUP = re.compile(r"\*\*|__")
_BLOB = re.compile(r"^[^\s:/?#]{1,200}$")  # een blob-id: geen adres, geen pad, geen schema
_THUMB = re.compile(r"([?&]thumb=)\d+")


class CrispAuthError(RuntimeError):
    """De koppeling is verlopen of geweigerd."""


class CrispLoginError(RuntimeError):
    """Crisp weigerde het e-mailadres of de code; de tekst is van onszelf en zegt wat te doen."""


class CrispBasketError(RuntimeError):
    """Crisp weigerde een wijziging in het mandje (een `_error` in het antwoord); de tekst is van onszelf."""


class RecipeUnavailable(RuntimeError):
    """Dit recept heeft geen ingrediënten en geen bereiding: niets om in Mealie te zetten (geen fout van Crisp zelf)."""


def _not_linked() -> RuntimeError:
    return connector_status.NotLinked(
        tr(
            "Crisp-account niet gekoppeld. De beheerder koppelt het bij Instellingen > Koppelen > Crisp.",
            "Crisp account not linked. The admin links it under Settings > Link > Crisp.",
        )
    )


def _user_agent() -> str:
    return f"MealieShopper/{about.version()} (+https://github.com/helmerzNL/MealieShopper)"


def generate_client_id() -> str:
    """Een nieuw apparaat-id, zoals de app het maakt: 20 letters en cijfers."""
    return "".join(secrets.choice(CLIENT_ID_CHARS) for _ in range(CLIENT_ID_LENGTH))


async def _call(method: str, path: str, client_id: str, body: Any = None) -> Any:
    """Eén verzoek aan Crisp met het apparaat-id als sleutel. Geeft het JSON-antwoord terug."""
    headers = {
        "Origin": ORIGIN,
        "Authorization": f"bearer {client_id}",
        "X-Crisp-Agent": AGENT,
        "User-Agent": _user_agent(),
        "Accept": "application/json",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    response: httpx.Response = await http_client.client("crisp").request(method, API + path, headers=headers, json=body, timeout=TIMEOUT)
    if response.status_code in (401, 403):
        # Bewust niet de tekst van Crisp zelf: de aanroeper kiest een eigen, begrijpelijke melding.
        raise CrispAuthError(tr("Crisp weigerde de sessie", "Crisp refused the session"))
    if response.status_code >= 400:
        raise RuntimeError(f"{response.status_code}: {response.text[:500]}")
    try:
        return response.json() if response.content else None
    except ValueError as exc:
        raise RuntimeError(tr("Crisp gaf een antwoord in een onbekend formaat", "Crisp returned an answer in an unknown format")) from exc


# --- koppeling ---------------------------------------------------------------------------


async def configured_client_id() -> str:
    return await auth.get_secret(CLIENT_SECRET)


async def country() -> str:
    value = (await auth.get_secret(COUNTRY_SECRET) or "").strip().lower()
    return value if value in COUNTRIES else "nl"


@connector_status.observe("crisp", "api", authenticated=True, auth_errors=(CrispAuthError,))
async def _authed(method: str, path: str, body: Any = None) -> Any:
    client_id = await configured_client_id()
    if not client_id:
        raise _not_linked()
    try:
        return await _call(method, path, client_id, body)
    except CrispAuthError as exc:
        raise CrispAuthError(
            tr(
                "Crisp-koppeling verlopen of geweigerd. Koppel opnieuw bij Instellingen > Koppelen > Crisp.",
                "Crisp link expired or refused. Link again under Settings > Link > Crisp.",
            )
        ) from exc


async def _save_link(client_id: str, chosen_country: str) -> None:
    await auth.set_secret(CLIENT_SECRET, client_id)
    await auth.set_secret(COUNTRY_SECRET, chosen_country)
    await auth.delete_secret(PENDING_SECRET)


async def _pending() -> dict[str, str]:
    raw = await auth.get_secret(PENDING_SECRET)
    try:
        pending = json.loads(raw) if raw else {}
    except ValueError:
        pending = {}
    if not isinstance(pending, dict) or not pending.get("clientId") or time.time() - float(pending.get("at") or 0) > PENDING_TTL_SECONDS:
        raise CrispLoginError(tr("Geen lopende Crisp-login. Vraag een nieuwe code aan.", "No Crisp login in progress. Request a new code."))
    return {key: str(pending.get(key) or "") for key in ("clientId", "email", "country")}


async def start_login(email: Any, chosen_country: Any = "nl") -> dict[str, Any]:
    """Vraag Crisp om een code per mail. Is dit apparaat-id al ingelogd, dan is de koppeling meteen klaar."""
    email = str(email or "").strip()
    chosen_country = str(chosen_country or "nl").strip().lower()
    if not email or "@" not in email:
        raise ValueError(tr("Vul het e-mailadres van je Crisp-account in", "Enter the email address of your Crisp account"))
    if chosen_country not in COUNTRIES:
        raise ValueError(tr("Kies Nederland of België", "Choose the Netherlands or Belgium"))
    client_id = generate_client_id()
    data = await _call("POST", "/user/login", client_id, {"email": email, "country": chosen_country})
    data = data if isinstance(data, dict) else {}
    if data.get("id"):
        await _save_link(client_id, chosen_country)
        return {"connected": True, "codeRequired": False}
    if data.get("error"):
        if data.get("error") == "webLogin":
            # Zo meldt Crisp een e-mailadres zonder account: de app stuurt je dan naar het aanmelden.
            raise CrispLoginError(
                tr(
                    "Crisp kent geen account met dit e-mailadres in dit land. Maak eerst een account aan in de Crisp-app.",
                    "Crisp has no account with this email address in this country. Create an account in the Crisp app first.",
                )
            )
        raise CrispLoginError(
            tr("Crisp weigerde de login: controleer het e-mailadres en het land", "Crisp refused the login: check the email address and the country")
        )
    await auth.set_secret(PENDING_SECRET, json.dumps({"clientId": client_id, "email": email, "country": chosen_country, "at": time.time()}))
    return {"connected": False, "codeRequired": True}


async def verify_login(code: Any) -> dict[str, Any]:
    """Bevestig de login met de code uit de mail; daarna hoort het apparaat-id bij het account."""
    code = str(code or "").strip()
    if not code:
        raise ValueError(tr("Geen code opgegeven", "No code provided"))
    pending = await _pending()
    data = await _call("POST", "/user/login", pending["clientId"], {"email": pending["email"], "code": code, "country": pending["country"]})
    data = data if isinstance(data, dict) else {}
    if data.get("id"):
        await _save_link(pending["clientId"], pending["country"])
        return {"connected": True}
    if data.get("error"):
        raise CrispLoginError(
            tr("Crisp weigerde de code: controleer hem of vraag een nieuwe aan", "Crisp refused the code: check it or request a new one")
        )
    raise RuntimeError(tr("Crisp gaf geen account terug", "Crisp returned no account"))


async def unlink() -> dict[str, Any]:
    """Ontkoppel. We melden het apparaat bij Crisp af zoals de app (als dat lukt) en wissen het id."""
    client_id = await configured_client_id()
    if client_id:
        try:
            await _call("POST", "/user/login", client_id, {"logout": True})
        except Exception:  # noqa: BLE001 - ontkoppelen moet ook lukken als Crisp niet bereikbaar is
            pass
    for key in (CLIENT_SECRET, COUNTRY_SECRET, PENDING_SECRET):
        await auth.delete_secret(key)
    connector_status.unlinked("crisp")
    return {"connected": False}


async def status(verify: bool = False) -> dict[str, Any]:
    """Is er een koppeling, en klopt die nog? Geeft geen persoonsgegevens terug."""
    connected = bool(await configured_client_id())
    result: dict[str, Any] = {"connected": connected, "codePending": False, "country": await country() if connected else None}
    try:
        await _pending()
        result["codePending"] = True
    except CrispLoginError:
        pass
    if verify and connected:
        try:
            user = await _authed("GET", "/user")
            if not (isinstance(user, dict) and user.get("id")):
                raise CrispAuthError(
                    tr(
                        "Crisp ziet dit apparaat niet meer als ingelogd. Koppel opnieuw.",
                        "Crisp no longer sees this device as logged in. Link again.",
                    )
                )
            result["verified"] = True
        except Exception as exc:  # noqa: BLE001 - de reden tonen we aan de beheerder
            result["verified"] = False
            if isinstance(exc, CrispAuthError):
                connector_status.failed("crisp", "api", "auth")
            # Onze eigen tekst bij een verlopen koppeling; bij andere fouten alleen het type, want het bericht kan een
            # stuk van het antwoord van Crisp bevatten.
            result["error"] = str(exc) if isinstance(exc, CrispAuthError) else type(exc).__name__
    return result


# --- producten ---------------------------------------------------------------------------


def _money(value: Any) -> float | None:
    """Crisp geeft bedragen als tekst met twee decimalen (`"2.49"`)."""
    if isinstance(value, bool):
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _image(value: Any, thumb: int = THUMB) -> str | None:
    """Het adres van de eerste foto, zoals de app het maakt (`BlobImage` en `resolveBlobUrl`).

    Crisp geeft meestal een blob-id; daar hoort `https://crispapp.nl/blob/<id>?thumb=<maat>` bij. Een volledig adres blijft
    zoals het is en een pad (`/asset/...`) komt op crispapp.nl. Al het andere (zoals `javascript:`) geeft geen foto.
    """
    if isinstance(value, list):
        value = next((v for v in value if v), None)
    if isinstance(value, dict):
        value = value.get("legacyParse")  # oudere vorm van een blob in de app (`blobParse`)
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.startswith("https://"):
        return value
    if value.startswith("/"):
        return ORIGIN + value
    if _BLOB.match(value):
        return f"{ORIGIN}{BLOB_PATH}{quote(value, safe='')}?thumb={thumb}"
    return None


def _resized(url: Any, thumb: int) -> Any:
    """Dezelfde blob-foto in een andere maat; een ander adres blijft zoals het is."""
    if isinstance(url, str) and url.startswith(ORIGIN + BLOB_PATH):
        return _THUMB.sub(lambda match: f"{match.group(1)}{thumb}", url)
    return url


def _text(value: Any) -> str:
    """Een tekstveld, of de titel als Crisp er een object van maakt."""
    if isinstance(value, dict):
        value = value.get("title") or value.get("label") or value.get("name")
    return value.strip() if isinstance(value, str) else ""


def _promo(product: dict[str, Any], price: float | None) -> dict[str, Any] | None:
    promotion = product.get("promotion") if isinstance(product.get("promotion"), dict) else {}
    label = (
        "" if promotion.get("isEmptyPromo") else _text(promotion.get("label")) or _text(promotion.get("title")) or _text(promotion.get("descrShort"))
    )
    before = _money(product.get("basePrice"))
    before = before if before is not None and price is not None and before > price else None
    if not label and before is None:
        return None
    return {"label": label or None, "priceBefore": before, "validFrom": None, "validUntil": None}


def product_summary(product: dict[str, Any]) -> dict[str, Any]:
    """Een product van Crisp in de vorm die de rest van MealieShopper kent (zoals Picnic en Jumbo)."""
    price = _money(product.get("price"))
    promo = _promo(product, price)
    supplier = product.get("supplier") if isinstance(product.get("supplier"), dict) else {}
    summary: dict[str, Any] = {
        "id": str(product.get("id") or ""),
        "title": _text(product.get("title")),
        "brand": _text(supplier.get("name")) or None,
        # Zonder gewicht is het een product per stuk; zo toont de app het ook.
        "unitSize": _text(product.get("weightIndication")) or "per stuk",
        "price": price,
        "image": _image(product.get("images")) or _image(product.get("image")),
        "isBonus": promo is not None,
        "url": None,  # Crisp heeft geen webwinkel waar een product op staat
        "available": product.get("deliverable") is not False and not product.get("unpublished"),
    }
    if promo:
        summary["promo"] = promo
    return summary


def _items(data: Any) -> list[dict[str, Any]]:
    items = data.get("data") if isinstance(data, dict) else data
    return [item for item in items or [] if isinstance(item, dict)]


async def search_products(query: str, limit: int = 5) -> list[dict[str, Any]]:
    term = str(query or "").strip()
    if not term:
        return []
    data = await _authed("POST", "/search", {"query": term, "cursor": False, "limit": max(SEARCH_LIMIT, limit)})
    products = [
        product_summary(item) for item in _items(data) if item.get("itemType", "product") == "product" and item.get("id") and item.get("title")
    ]
    return [product for product in products if product["available"]][: max(1, limit)]


async def search_product(query: str) -> dict[str, Any] | None:
    found = await search_products(query, 1)
    return found[0] if found else None


def candidate(product: dict[str, Any], quantity: Any, unit: Any) -> dict[str, Any]:
    """Zelfde vorm als de kandidaten die de AH-controlelijst toont."""
    packs, doubt = assess_packs(quantity, unit, product.get("unitSize"))
    return {
        "productId": product["id"],
        "title": product["title"],
        "brand": product.get("brand"),
        "unitSize": product.get("unitSize"),
        "price": product.get("price"),
        "image": product.get("image"),
        # Crisp heeft geen productpagina, dus de foto is wat je ziet; in het groot in een grotere maat.
        "imageLarge": _resized(product.get("image"), THUMB_LARGE),
        "isBonus": bool(product.get("isBonus")),
        "deal": deals.candidate_deal("crisp", product),
        "url": None,
        "packs": packs,
        "doubt": doubt,
    }


# --- mandje ------------------------------------------------------------------------------


def _basket_products(basket: Any) -> list[tuple[str, dict[str, Any]]]:
    """De producten in het mandje: Crisp geeft een object met het product-id als sleutel."""
    products = basket.get("products") if isinstance(basket, dict) else None
    if isinstance(products, dict):
        pairs = [(str(key), value) for key, value in products.items()]
    else:
        pairs = [(str((value or {}).get("id") or ""), value) for value in products or []]
    return [(key, value) for key, value in pairs if key and isinstance(value, dict)]


def _count(line: dict[str, Any]) -> int:
    try:
        return max(0, int(line.get("count") or 0))
    except (TypeError, ValueError):
        return 0


def _max_count(line: dict[str, Any]) -> int | None:
    """Hoeveel Crisp er hooguit van kan leveren: de hoogste waarde in `available` (`{dag: aantal}`), zoals de app."""
    available = line.get("available")
    if not isinstance(available, dict):
        return None
    counts = [value for value in available.values() if isinstance(value, int) and not isinstance(value, bool)]
    return max(counts) if counts else None


def cart_summary(basket: Any) -> dict[str, Any]:
    """Het Crisp-mandje in een compacte vorm, zoals het mandje van Picnic."""
    items = []
    for product_id, line in _basket_products(basket):
        quantity = _count(line)
        if not quantity:
            continue
        price = _money(line.get("totalPrice"))
        if price is None and _money(line.get("price")) is not None:
            price = round(_money(line.get("price")) * quantity, 2)
        listed = _money(line.get("totalBasePrice"))
        items.append(
            {
                "id": product_id,
                "title": _text(line.get("title")),
                "quantity": quantity,
                "unitSize": _text(line.get("weightIndication")) or None,
                "price": price,
                # De prijs zonder korting, alleen als die hoger is: dan toont het mandje hem doorgestreept.
                "listPrice": listed if listed is not None and price is not None and listed > price else None,
                "maxCount": _max_count(line),
                "image": _image(line.get("images")) or _image(line.get("image")),
            }
        )
    prices = [item["price"] for item in items if item["price"] is not None]
    basket = basket if isinstance(basket, dict) else {}
    needed = _money(basket.get("neededForMOV"))
    return {
        "items": items,
        "totalCount": sum(item["quantity"] for item in items),
        "totalPrice": round(sum(prices), 2) if prices else None,
        # Wat je in de app betaalt, met bezorg- en servicekosten en statiegeld.
        "checkoutTotal": _money(basket.get("payPrice")) or _money(basket.get("finalPrice")),
        "minimumOrder": _money(basket.get("mov")),
        "stillNeeded": needed if needed is not None and needed > 0 else None,
    }


def _counts(basket: Any) -> dict[str, int]:
    return {product_id: _count(line) for product_id, line in _basket_products(basket)}


async def get_cart() -> dict[str, Any]:
    return cart_summary(await _authed("GET", "/basket/main"))


async def _put_basket(products: dict[str, Any]) -> Any:
    """Eén wijziging in het mandje. Weigert Crisp die (`_error`), dan bewaart Crisp niets en melden we dat."""
    basket = await _authed("PUT", "/basket/main", {"products": products})
    if isinstance(basket, dict) and basket.get("_error"):
        # De tekst van Crisp (bedoeld voor de app) geven we niet door; de reden staat ook niet vast.
        raise CrispBasketError(
            tr(
                "Crisp paste het mandje niet aan. Misschien is het product (zoveel) niet leverbaar; kijk in de Crisp-app.",
                "Crisp did not change the basket. The product may not be available (in that number); check the Crisp app.",
            )
        )
    return basket


async def add_to_cart(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Zet producten in het Crisp-winkelmandje. Plaatst nooit een bestelling.

    Eén verzoek voor alles, met het nieuwe aantal per product (wat er al lag plus wat erbij komt), zoals de app een
    lijst producten tegelijk toevoegt. Daarna vergelijken we per product of het aantal echt is gestegen: een product
    dat Crisp nu niet kan leveren, blijft staan en melden we terug.
    """
    wanted: dict[str, int] = {}
    for item in items:
        product_id = str(item.get("productId") or "").strip()
        if _ID.match(product_id):
            wanted[product_id] = wanted.get(product_id, 0) + normalize_quantity(item.get("quantity"))
    if not wanted:
        return {"added": [], "failed": [], "cart": None}
    current = await _authed("GET", "/basket/main")
    before = _counts(current)
    changes = {product_id: {"count": before.get(product_id, 0) + count, "from": FROM} for product_id, count in wanted.items()}
    try:
        basket = await _put_basket(changes)
    except CrispBasketError as exc:
        # Crisp nam de hele wijziging niet aan: niets is toegevoegd.
        failed = [{"productId": product_id, "error": str(exc)} for product_id in wanted]
        return {"added": [], "failed": failed, "cart": cart_summary(current)}
    after = _counts(basket)
    added: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for product_id, count in wanted.items():
        grew = after.get(product_id, 0) - before.get(product_id, 0)
        if grew > 0:
            added.append({"productId": product_id, "quantity": min(grew, count)})
        else:
            failed.append(
                {
                    "productId": product_id,
                    "error": tr(
                        "Crisp zette dit product niet in het mandje (niet leverbaar?)",
                        "Crisp did not put this product in the basket (not available?)",
                    ),
                }
            )
    return {"added": added, "failed": failed, "cart": cart_summary(basket)}


async def set_quantity(product_id: Any, quantity: Any) -> dict[str, Any]:
    """Zet een product op een exact aantal; 0 haalt het weg. Zoals de app: het nieuwe aantal in één `PUT`."""
    product_id = str(product_id or "").strip()
    if not _ID.match(product_id):
        raise ValueError(tr("Geen geldig product", "Not a valid product"))
    if isinstance(quantity, bool) or not isinstance(quantity, (int, float, str)):
        raise ValueError(tr("Geen geldig aantal", "Not a valid number"))
    try:
        number = float(quantity)
    except ValueError as exc:
        raise ValueError(tr("Geen geldig aantal", "Not a valid number")) from exc
    if number != int(number) or not 0 <= number <= MAX_CART_QUANTITY:
        raise ValueError(tr(f"Kies een aantal van 0 tot {MAX_CART_QUANTITY}", f"Choose a number from 0 to {MAX_CART_QUANTITY}"))
    return cart_summary(await _put_basket({product_id: {"count": int(number), "from": FROM}}))


async def clear_cart() -> dict[str, Any]:
    """Haal alle losse producten uit het mandje, in één `PUT` met aantal 0 per product.

    De app leegt het mandje met `products: "clear"`, maar alleen samen met recepten en maaltijdboxen; aantal 0 is de
    vorm die de app per product gebruikt. Recepten die je in de Crisp-app in het mandje zette, blijven staan.
    """
    current = await _authed("GET", "/basket/main")
    ids = [product_id for product_id, line in _basket_products(current) if _count(line) and _ID.match(product_id)]
    if not ids:
        return {"removed": 0, "cart": cart_summary(current)}
    basket = await _put_basket({product_id: {"count": 0, "from": FROM} for product_id in ids})
    return {"removed": len(ids), "cart": cart_summary(basket)}


# --- bestellingen en favorieten ---------------------------------------------------------

MAX_OPEN_ORDERS = 5  # zoveel aankomende bestellingen halen we live op
# `fulfillStatus` van een bestelling (app/types/interfaces.ts): nog niet bezorgd, bezorgd, of geannuleerd.
OPEN_STATUSES = {"ready", "picked", "delivery"}
CANCELLED_STATUSES = {"cancel"}


def _order_header(order: dict[str, Any]) -> dict[str, Any]:
    """Wat we van een bestelling tonen en bewaren: dag, tijdvak, status en totaal. Geen adres, IBAN of betaalwijze."""
    slot = order.get("deliverySlot") if isinstance(order.get("deliverySlot"), dict) else {}
    total = next((_money(order.get(key)) for key in ("paidPrice", "payPrice", "finalPrice") if _money(order.get(key)) is not None), None)
    return {
        "id": str(order.get("id") or ""),
        "status": str(order.get("fulfillStatus") or "").strip().lower() or None,
        "deliveryDate": str(slot.get("date") or "")[:10] or None,
        "windowStart": slot.get("tsStart") if isinstance(slot.get("tsStart"), str) else None,
        "windowEnd": slot.get("tsEnd") if isinstance(slot.get("tsEnd"), str) else None,
        "total": total,
    }


def _order_items(order: dict[str, Any]) -> list[dict[str, Any]]:
    """De producten van een bestelling, in de vorm van het mandje."""
    return cart_summary({"products": order.get("products")})["items"]


async def order_history_page(cursor: Any = None) -> tuple[list[dict[str, Any]], str | None]:
    """Eén pagina van je bestelgeschiedenis (nieuwste eerst) en de cursor voor de volgende; zonder cursor is dit de laatste."""
    path = "/order/history" + (f"?cursor={quote(str(cursor), safe='')}" if cursor else "")
    data = await _authed("GET", path)
    orders = []
    for entry in data.get("data") or [] if isinstance(data, dict) else []:
        # Abonnementsbestellingen (maaltijdboxen) hebben een andere vorm; die tonen we niet.
        item = entry.get("item") if isinstance(entry, dict) and entry.get("type", "order") == "order" else None
        if isinstance(item, dict) and item.get("id"):
            orders.append(_order_header(item))
    next_cursor = data.get("cursor") if isinstance(data, dict) else None
    return orders, (str(next_cursor) if next_cursor else None)


def _order_id(value: Any) -> str:
    order_id = str(value or "").strip()
    if not _ID.match(order_id):
        raise ValueError(tr("Ongeldige bestelling", "Invalid order"))
    return order_id


async def get_order(order_id: Any) -> dict[str, Any]:
    """Eén bestelling met de producten, live bij Crisp."""
    data = await _authed("GET", f"/order/{_order_id(order_id)}")
    order = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
    if not isinstance(order, dict) or not order.get("id"):
        raise RuntimeError(tr("Crisp gaf de bestelling in een onbekend formaat", "Crisp returned the order in an unknown format"))
    items = _order_items(order)
    return {**_order_header(order), "items": items, "itemCount": sum(item["quantity"] for item in items), "itemsSynced": True}


async def get_open_orders() -> list[dict[str, Any]]:
    """De bestellingen die nog bezorgd worden (`/order/count` geeft hun id's), met het aantal producten."""
    data = await _authed("GET", "/order/count")
    ids = [str(value) for value in (data.get("openOrderIds") or [] if isinstance(data, dict) else []) if _ID.match(str(value))]
    orders = []
    for order_id in ids[:MAX_OPEN_ORDERS]:
        order = await get_order(order_id)
        orders.append({key: value for key, value in order.items() if key != "items"})
    return sorted(orders, key=lambda order: str(order.get("windowStart") or order.get("deliveryDate") or ""))


async def _saved_entries() -> list[dict[str, Any]]:
    """De lijst "Door jou bewaard" (`GET /saved/list`): producten en recepten door elkaar, als `{type, item}`."""
    data = await _authed("GET", "/saved/list")
    entries = data.get("items") if isinstance(data, dict) else None
    return [entry for entry in entries or [] if isinstance(entry, dict)]


async def get_favorites() -> dict[str, Any]:
    """Je bewaarde producten ("Door jou bewaard" in de app). De recepten uit die lijst staan bij `get_saved_recipes`."""
    products = []
    seen: set[str] = set()
    for entry in await _saved_entries():
        item = entry.get("item") if entry.get("type") == "product" else None
        if isinstance(item, dict) and item.get("id") and item.get("title"):
            product = product_summary(item)
            if product["id"] not in seen:
                seen.add(product["id"])
                products.append(product)
    return {"products": products, "total": len(products)}


# --- aanbiedingen ------------------------------------------------------------------------


def _offer(product: dict[str, Any], label: str = "") -> dict[str, Any] | None:
    """Een product uit de aanbiedingen in de vorm van `offers.sync` (zoals Picnic en Jumbo)."""
    summary = product_summary(product)
    if not summary["id"] or not summary["title"]:
        return None
    promo = summary.get("promo") or {}
    return {
        "id": summary["id"],
        "title": summary["title"],
        "brand": summary["brand"],
        "unitSize": summary["unitSize"],
        "price": summary["price"],
        "priceBefore": promo.get("priceBefore"),
        "promoLabel": promo.get("label") or label or None,
        "image": summary["image"],
        "url": None,
        # De looptijd staat alleen per actie (`/promo/{id}`); zonder datum staat de aanbieding bij de huidige week.
        "validFrom": None,
        "validUntil": None,
    }


@connector_status.observe("crisp", "offers", authenticated=True, auth_errors=(CrispAuthError,))
async def get_offers() -> list[dict[str, Any]]:
    """De aanbiedingen van deze week, zoals het tabblad Promo van de app ze toont (`/promo/current`).

    De pagina bestaat uit blokken: losse producten en groepen producten (met prijs en actie), en acties met hun producten
    (zonder prijs; de titel van de actie is dan het label).
    """
    data = await _authed("GET", "/promo/current")
    section = data.get("promo") if isinstance(data, dict) and isinstance(data.get("promo"), dict) else {}
    found: dict[str, dict[str, Any]] = {}

    def add(product: Any, label: str = "") -> None:
        if isinstance(product, dict):
            offer = _offer(product, label)
            if offer and offer["id"] not in found:
                found[offer["id"]] = offer

    for block in section.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        add(block.get("product"))
        for product in block.get("products") or []:
            add(product)
        promotion = block.get("promotion") if isinstance(block.get("promotion"), dict) else None
        if promotion:
            label = _text(promotion.get("title")) or _text(promotion.get("descrShort"))
            for product in promotion.get("products") or []:
                add(product, label)
    if not found:
        raise RuntimeError(
            tr(
                "Crisp gaf geen aanbiedingen (de promopagina is leeg of anders van vorm)",
                "Crisp returned no offers (the promo page is empty or has a different shape)",
            )
        )
    return list(found.values())


# --- recepten ----------------------------------------------------------------------------


def _minutes(recipe: dict[str, Any]) -> int | None:
    methods = recipe.get("cookingMethods") if isinstance(recipe.get("cookingMethods"), dict) else {}
    short = methods.get("short") if isinstance(methods.get("short"), dict) else {}
    minutes = short.get("minutes")
    return minutes if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0 else None


def _portions(recipe: dict[str, Any]) -> int | None:
    portions = recipe.get("portions")
    return portions if isinstance(portions, int) and not isinstance(portions, bool) and portions > 0 else None


def _share_url(recipe: dict[str, Any]) -> str | None:
    url = recipe.get("shareUrl")
    return url if isinstance(url, str) and url.startswith("https://") else None


def recipe_summary(recipe: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(recipe.get("id") or ""),
        "name": _text(recipe.get("title")),
        "image": _image(recipe.get("images")) or _image(recipe.get("image")),
        "minutes": _minutes(recipe),
        "portions": _portions(recipe),
        "tags": [tag for tag in (_text(recipe.get("subTitle")),) if tag],
    }


# Wat geen gewoon recept is. `itemType` in de zoekresultaten: producten en tekstblokken. `type` van een recept: een bundel
# (meerdere recepten), een eigen recept of een maaltijdbox (`RecipeType` en `RecipeEntityType` in de app). Een soort die
# hier niet staat, telt als recept: zo valt een nieuwe soort van Crisp niet stil weg.
_NOT_RECIPE_ITEMS = {"product", "text"}
_NOT_PLAIN_RECIPES = {"bundle", "user", "userRecipe", "mealkit", "mealkitRecipe"}


def _plain_recipe(item: dict[str, Any]) -> bool:
    """Eén gewoon recept. Een bundel, een eigen recept of een recept uit een maaltijdbox niet."""
    return item.get("itemType") not in _NOT_RECIPE_ITEMS and str(item.get("type") or "") not in _NOT_PLAIN_RECIPES and bool(item.get("id"))


def _recipe_cards(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Kaarten van gewone recepten met een naam, zonder dubbelen, in de volgorde van Crisp."""
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not _plain_recipe(item):
            continue
        card = recipe_summary(item)
        if card["name"] and card["id"] not in seen:
            seen.add(card["id"])
            cards.append(card)
    return cards


async def search_recipes(query: Any) -> dict[str, Any]:
    """Zoek in de recepten van Crisp, zoals het receptenzoeken in de app. Bundels (meerdere recepten) laten we weg."""
    term = str(query or "").strip()
    if not term:
        raise ValueError(tr("Zoekterm ontbreekt", "Search term missing"))
    data = await _authed("POST", "/search/recipe", {"query": term, "cursor": False, "limit": RECIPE_SEARCH_LIMIT})
    recipes = _recipe_cards(_items(data))
    return {"recipes": recipes, "total": len(recipes)}


async def _favorite_recipe_items() -> list[dict[str, Any]]:
    """De groep Favorieten van de receptenpagina in de app (`GET /recipe/favorites`): `{id, items: [...], total, ...}`."""
    data = await _authed("GET", "/recipe/favorites")
    items = data.get("items") if isinstance(data, dict) else None
    return [item for item in items or [] if isinstance(item, dict)]


async def _saved_recipe_items() -> list[dict[str, Any]]:
    """De recepten in "Door jou bewaard" (`GET /saved/list`); dezelfde lijst als `get_favorites`, die de producten neemt."""
    return [entry["item"] for entry in await _saved_entries() if entry.get("type") == "recipe" and isinstance(entry.get("item"), dict)]


async def get_saved_recipes() -> dict[str, Any]:
    """Je favoriete recepten, zoals de app ze toont, zonder dubbelen en net als bij het zoeken alleen gewone recepten.

    Het hartje bij een recept zet het in `recipeIds` van `/saved`. Waar de app dat terugtoont, hangt af van een experiment
    (`202308:yourShop-saved`): met het experiment bij "Door jou bewaard" (`/saved/list`), zonder als Favorieten bovenaan
    de receptenpagina (`/recipe/favorites`). Daarom lezen we allebei; eerst de favorieten. Lukt er één niet (anders dan
    een verlopen koppeling), dan telt de andere; lukken ze allebei niet, dan de fout van de eerste.
    """
    items: list[dict[str, Any]] = []
    failed: Exception | None = None
    reached = 0
    for fetch in (_favorite_recipe_items, _saved_recipe_items):
        try:
            items.extend(await fetch())
        except CrispAuthError:
            raise  # de koppeling zelf is stuk: de andere bron helpt niet
        except Exception as exc:  # noqa: BLE001 - de andere bron kan wel lukken
            failed = failed or exc
            continue
        reached += 1
    if not reached and failed:
        raise failed
    recipes = _recipe_cards(items)
    return {"recipes": recipes, "total": len(recipes)}


def _recipe_id(value: Any) -> str:
    recipe_id = str(value or "").strip()
    if not _ID.match(recipe_id):
        raise ValueError(tr("Geen geldig recept", "Not a valid recipe"))
    return recipe_id


valid_recipe_id = _recipe_id  # voor de bulk-import (recipe_bulk.py)


def _plain(value: Any) -> str:
    return re.sub(r"\s+", " ", _MARKUP.sub("", str(value or ""))).strip()


def recipe_details(recipe: dict[str, Any]) -> dict[str, Any]:
    """Eén recept met ingrediënten en bereiding, in de vorm die het receptdetail van MealieShopper toont."""
    ingredients = []
    for group in recipe.get("ingredientGroups") or []:
        if not isinstance(group, dict):
            continue
        for ingredient in group.get("ingredients") or []:
            if not isinstance(ingredient, dict):
                continue
            name = _plain(ingredient.get("formattedName"))
            if not name:
                continue
            quantity = _plain(ingredient.get("formattedQuantity"))
            product = ingredient.get("product") if isinstance(ingredient.get("product"), dict) else {}
            ingredients.append(
                {
                    "line": f"{quantity} {name}".strip(),
                    "name": name,
                    "productId": str(ingredient.get("productId") or product.get("id") or "") or None,
                    "addSelf": group.get("groupType") == "addSelf" or ingredient.get("type") == "addSelf",
                }
            )
    steps = [_plain(step.get("instruction") if isinstance(step, dict) else step) for step in recipe.get("instructions") or []]
    return {
        "id": str(recipe.get("id") or ""),
        "name": _text(recipe.get("title")),
        "description": _plain(recipe.get("description")) or _text(recipe.get("subTitle")),
        "image": _image(recipe.get("images"), THUMB_LARGE) or _image(recipe.get("image"), THUMB_LARGE),
        "portions": _portions(recipe),
        "minutes": _minutes(recipe),
        "ingredients": ingredients,
        "steps": [step for step in steps if step],
        "url": _share_url(recipe),
    }


async def get_recipe(recipe_id: Any) -> dict[str, Any]:
    recipe = await _authed("GET", f"/recipe/{_recipe_id(recipe_id)}")
    if not isinstance(recipe, dict) or not recipe.get("title"):
        raise RuntimeError(tr("Crisp gaf het recept in een onbekend formaat", "Crisp returned the recipe in an unknown format"))
    return recipe_details(recipe)


def jsonld(recipe: dict[str, Any]) -> dict[str, Any]:
    """Het recept als schema.org Recipe; Mealie importeert dat zonder een webpagina op te halen."""
    lines = [item["line"] for item in recipe["ingredients"]]
    steps = [{"@type": "HowToStep", "text": text} for text in recipe["steps"]]
    if not lines and not steps:
        raise RecipeUnavailable(tr("Dit Crisp-recept heeft geen ingrediënten of bereiding", "This Crisp recipe has no ingredients or steps"))
    data: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "Recipe",
        "name": recipe["name"],
        "recipeIngredient": lines,
        "recipeInstructions": steps,
    }
    if recipe.get("description"):
        data["description"] = recipe["description"]
    if recipe.get("image"):
        data["image"] = [recipe["image"]]
    if recipe.get("portions"):
        data["recipeYield"] = str(recipe["portions"])
    if recipe.get("minutes"):
        data["totalTime"] = f"PT{recipe['minutes']}M"
    return data


def source_url(recipe_id: Any) -> str:
    """Mealie bewaart waar een recept vandaan komt; Crisp-recepten hebben geen webpagina, dus de site van Crisp."""
    return f"{SOURCE_URL}#recipe-{_recipe_id(recipe_id)}"


# --- verkenner ---------------------------------------------------------------------------


def _keys(value: Any) -> list[str]:
    return sorted(value) if isinstance(value, dict) else []


def _failure(exc: Exception) -> str:
    """Wat er misging, zonder de tekst van Crisp: onze eigen melding, de HTTP-status of alleen het soort fout."""
    if isinstance(exc, CrispAuthError):
        return str(exc)
    status_code = re.match(r"^(\d{3}):", str(exc))
    return f"HTTP {status_code.group(1)}" if status_code else type(exc).__name__


async def explore() -> dict[str, Any]:
    """Roep de routes aan die MealieShopper gebruikt en meld welke werken en welke velden erin zitten.

    Alleen lezen: er wordt niets in het mandje gezet. Het rapport bevat alleen veldnamen en aantallen, geen namen,
    adressen, prijzen of id's, en is daarom veilig te delen.
    """
    report: dict[str, Any] = {"linked": bool(await configured_client_id()), "agent": AGENT, "checks": []}
    if not report["linked"]:
        return report

    async def check(name: str, route: str, path: str, body: Any = None, inspect: Any = None) -> Any:
        # `route` is de route zonder id's, zodat het rapport geen product- of recept-id bevat.
        method = route.split(" ", 1)[0]
        entry: dict[str, Any] = {"name": name, "route": route}
        try:
            data = await _authed(method, path, body)
            entry["ok"] = True
            entry["fields"] = _keys(data)
            if inspect:
                entry.update(inspect(data))
        except Exception as exc:  # noqa: BLE001 - het rapport meldt wat er misging, zonder de tekst van Crisp
            entry["ok"] = False
            entry["error"] = _failure(exc)
            data = None
        report["checks"].append(entry)
        return data

    def first(items: list[dict[str, Any]], kind: str) -> dict[str, Any]:
        return next((item for item in items if item.get("itemType", kind) == kind), {})

    await check("user", "GET /user", "/user", inspect=lambda data: {"loggedIn": bool(isinstance(data, dict) and data.get("id"))})
    found = await check(
        "search",
        "POST /search",
        "/search",
        {"query": "melk", "cursor": False, "limit": SEARCH_LIMIT},
        inspect=lambda data: {"count": len(_items(data)), "itemFields": _keys(first(_items(data), "product"))},
    )
    product = first(_items(found), "product")
    if product.get("id"):
        await check("product", "GET /product/:id", f"/product/{product['id']}")
    await check(
        "basket",
        "GET /basket/main",
        "/basket/main",
        inspect=lambda data: {
            "productCount": len(_basket_products(data)),
            "productFields": _keys(next((line for _, line in _basket_products(data)), {})),
        },
    )
    recipes = await check(
        "recipeSearch",
        "POST /search/recipe",
        "/search/recipe",
        {"query": "pasta", "cursor": False, "limit": SEARCH_LIMIT},
        inspect=lambda data: {"count": len(_items(data)), "itemFields": _keys(first(_items(data), "recipe"))},
    )
    recipe = first(_items(recipes), "recipe")
    if recipe.get("id"):

        def recipe_shape(data: Any) -> dict[str, Any]:
            groups = data.get("ingredientGroups") if isinstance(data, dict) else None
            group = groups[0] if isinstance(groups, list) and groups and isinstance(groups[0], dict) else {}
            ingredient = (group.get("ingredients") or [{}])[0]
            steps = data.get("instructions") if isinstance(data, dict) else None
            return {
                "groupFields": _keys(group),
                "ingredientFields": _keys(ingredient),
                "instructionFields": _keys(steps[0]) if isinstance(steps, list) and steps else [],
            }

        await check("recipe", "GET /recipe/:id", f"/recipe/{recipe['id']}", inspect=recipe_shape)

    # Bestellingen, favorieten en aanbiedingen: alleen soorten, aantallen en veldnamen.
    def history_shape(data: Any) -> dict[str, Any]:
        entries = [entry for entry in (data.get("data") or [] if isinstance(data, dict) else []) if isinstance(entry, dict)]
        order = next((entry.get("item") for entry in entries if entry.get("type") == "order" and isinstance(entry.get("item"), dict)), {})
        return {
            "count": len(entries),
            "types": sorted({str(entry.get("type")) for entry in entries}),
            "orderFields": _keys(order),
            "slotFields": _keys(order.get("deliverySlot")),
            "statuses": sorted({str(entry["item"].get("fulfillStatus")) for entry in entries if isinstance(entry.get("item"), dict)}),
            "hasCursor": bool(isinstance(data, dict) and data.get("cursor")),
        }

    history = await check("orderHistory", "GET /order/history", "/order/history", inspect=history_shape)
    order = next(
        (entry.get("item") for entry in ((history or {}).get("data") or []) if isinstance(entry, dict) and entry.get("type") == "order"), None
    )
    if isinstance(order, dict) and order.get("id"):

        def order_shape(data: Any) -> dict[str, Any]:
            inner = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
            products = inner.get("products") if isinstance(inner, dict) else None
            line = products[0] if isinstance(products, list) and products and isinstance(products[0], dict) else {}
            return {"orderFields": _keys(inner), "productFields": _keys(line)}

        await check("order", "GET /order/:id", f"/order/{order['id']}", inspect=order_shape)
    await check(
        "openOrders",
        "GET /order/count",
        "/order/count",
        inspect=lambda data: {
            "openCount": len(data.get("openOrderIds") or []) if isinstance(data, dict) else 0,
        },
    )

    def saved_shape(data: Any) -> dict[str, Any]:
        items = [entry for entry in (data.get("items") or [] if isinstance(data, dict) else []) if isinstance(entry, dict)]
        product_entry = next((entry.get("item") for entry in items if entry.get("type") == "product"), {})
        # Een bewaard recept: zijn velden laten zien of het een volledig recept is (zoals de kaarten van het zoeken).
        recipe_entry = next((entry.get("item") for entry in items if entry.get("type") == "recipe"), {})
        return {
            "count": len(items),
            "types": sorted({str(entry.get("type")) for entry in items}),
            "productFields": _keys(product_entry),
            "recipeFields": _keys(recipe_entry),
            "recipeKinds": sorted(
                {
                    str(entry["item"].get("type") or "recipe")
                    for entry in items
                    if entry.get("type") == "recipe" and isinstance(entry.get("item"), dict)
                }
            ),
            "hasCursor": bool(isinstance(data, dict) and data.get("cursor")),
        }

    await check("favorites", "GET /saved/list", "/saved/list", inspect=saved_shape)

    def favorite_recipes_shape(data: Any) -> dict[str, Any]:
        items = [item for item in (data.get("items") or [] if isinstance(data, dict) else []) if isinstance(item, dict)]
        total = data.get("total") if isinstance(data, dict) else None
        return {
            "count": len(items),
            "total": total if isinstance(total, int) and not isinstance(total, bool) else None,
            "itemFields": _keys(items[0] if items else {}),
            "itemTypes": sorted({str(item.get("type") or "recipe") for item in items}),
        }

    # De favoriete recepten (het hartje): zonder het experiment yourShop-saved staan ze alleen hier, niet in /saved/list.
    await check("recipeFavorites", "GET /recipe/favorites", "/recipe/favorites", inspect=favorite_recipes_shape)

    def promo_shape(data: Any) -> dict[str, Any]:
        section = data.get("promo") if isinstance(data, dict) and isinstance(data.get("promo"), dict) else {}
        blocks = [block for block in section.get("blocks") or [] if isinstance(block, dict)]
        kinds: dict[str, int] = {}
        for block in blocks:
            kind = str(block.get("type") or "+".join(sorted(key for key in ("product", "products", "promotion") if key in block)) or "?")
            kinds[kind] = kinds.get(kind, 0) + 1
        promotion = next((block["promotion"] for block in blocks if isinstance(block.get("promotion"), dict)), {})
        product_block = next((block["product"] for block in blocks if isinstance(block.get("product"), dict)), {})
        return {
            "blockKinds": kinds,
            "blockFields": sorted({key for block in blocks for key in block}),
            "promotionFields": _keys(promotion),
            "productFields": _keys(product_block),
            "productPromotionFields": _keys(product_block.get("promotion")),
        }

    await check("offers", "GET /promo/current", "/promo/current", inspect=promo_shape)
    report["working"] = sum(1 for entry in report["checks"] if entry.get("ok"))
    return report
