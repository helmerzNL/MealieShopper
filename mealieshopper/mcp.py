"""MCP-server (Model Context Protocol) zodat Claude, ChatGPT en Copilot MealieShopper kunnen bevragen.

Streamable HTTP, zonder sessies en zonder streams: elk JSON-RPC-verzoek is een POST dat direct een
JSON-antwoord krijgt. De tools lezen (weekmenu, recepten zoeken, AH-lijstjes en -producten), kunnen een
recept in Mealie importeren en een onjuiste koppeling tussen ingrediënt en aanbieding melden (verbergen, ongedaan te maken). Er is bewust geen tool die het AH-, Picnic- of Jumbo-mandje vult
of iets verwijdert.

Toegang loopt via OAuth (zie oauth.py). De server staat alleen aan als de app zelf inloggen
vraagt, zodat de MCP-ingang nooit open staat op een installatie zonder beveiliging.
"""

from __future__ import annotations

import datetime
import json
from typing import Any, Awaitable, Callable

from . import (
    ah,
    ah_lists,
    ah_orders,
    ah_recipes,
    auth,
    crisp,
    error_message,
    jumbo,
    jumbo_lists,
    jumbo_orders,
    jumbo_recipes,
    mealie,
    nutrition,
    offers,
    picnic,
    picnic_orders,
    picnic_recipes,
    prices,
    recipe_nutrition,
    server_settings,
    urls,
)

LATEST_PROTOCOL = "2025-06-18"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_RESULT_CHARS = 60_000
MAX_LIST_ITEMS = 200


async def enabled() -> tuple[bool, str]:
    """Staat de MCP-server aan, en zo niet: waarom niet (een korte code voor de interface)."""
    if not (await server_settings.mcp_setting())[0]:
        return False, "disabled"
    if not await auth.auth_required() or not await auth.credentials_exist():
        return False, "no_login"
    return True, ""


class ToolError(Exception):
    """Een fout die de AI mag lezen (komt terug als resultaat met isError, niet als protocolfout)."""


# --- tools ---------------------------------------------------------------------------------------


def _week_start(day: datetime.date, first: int) -> datetime.date:
    """De eerste dag van de week waar `day` in valt; `first` telt zoals Mealie (0 = zondag, 1 = maandag ... 6 = zaterdag)."""
    return day - datetime.timedelta(days=(day.isoweekday() - first) % 7)


def _parse_date(value: Any, default: datetime.date) -> datetime.date:
    if value in (None, ""):
        return default
    try:
        return datetime.date.fromisoformat(str(value))
    except ValueError:
        raise ToolError("Datum moet het formaat JJJJ-MM-DD hebben, bijvoorbeeld 2026-10-19") from None


def _text(value: Any, limit: int = 300) -> str:
    return " ".join(str(value or "").split())[:limit]


# Voedingswaarden voor een AI: per portie of samen, met de eenheid in de naam en zout in gram (uit natrium, zie nutrition.py).
_NUTRITION_OUT = (
    ("kcal", "calories", 0),
    ("proteinG", "proteinContent", 1),
    ("fatG", "fatContent", 1),
    ("saturatedFatG", "saturatedFatContent", 1),
    ("carbsG", "carbohydrateContent", 1),
    ("sugarG", "sugarContent", 1),
    ("fiberG", "fiberContent", 1),
)


def _found(items: Any) -> dict[str, float]:
    """De waarden uit een lijst `[{key, quantity, unit}]` (zoals een kaart, maaltijd of recept ze geeft)."""
    return {
        item["key"]: float(item["quantity"])
        for item in items or []
        if isinstance(item, dict) and item.get("key") in nutrition.UNITS and isinstance(item.get("quantity"), (int, float))
    }


def _nutrition_out(found: dict[str, float]) -> dict[str, Any] | None:
    """`{kcal, proteinG, fatG, saturatedFatG, carbsG, sugarG, fiberG, saltG}` (None per onbekende waarde), of None zonder waarden."""
    if not found:
        return None
    out: dict[str, Any] = {}
    for name, field, decimals in _NUTRITION_OUT:
        amount = found.get(field)
        out[name] = None if amount is None else (round(amount) if not decimals else round(amount, decimals))
    salt = nutrition.salt_g(found.get("sodiumContent"))
    out["saltG"] = None if salt is None else round(salt, 2)
    return out


async def tool_week_menu(args: dict[str, Any]) -> Any:
    if args.get("start_date") in (None, ""):
        # Alleen dan is de eerste dag van de week nodig (die kan Mealie vragen).
        start = _week_start(datetime.date.today(), (await mealie.week_start())["day"])
    else:
        start = _parse_date(args.get("start_date"), datetime.date.today())
    days = max(1, min(14, int(args.get("days") or 7)))
    end = start + datetime.timedelta(days=days - 1)
    entries = await mealie.get_meal_plan_with_recipes(start.isoformat(), end.isoformat())
    meals = []
    for entry in sorted(entries, key=lambda item: (item.get("date") or "", item.get("entryType") or "")):
        recipe = entry.get("recipe") or {}
        detail = entry.get("recipeDetail") or {}
        slug = recipe.get("slug")
        meals.append(
            {
                "id": entry.get("id"),
                "date": entry.get("date"),
                "meal": entry.get("entryType"),
                "recipe": recipe.get("name") or entry.get("title") or "",
                "note": _text(entry.get("text"), 500) or None,
                "url": await mealie.recipe_page_url(slug) if slug else None,
                # De porties uit de planner van Mealie; de ingrediënten hieronder zijn daarvoor al omgerekend.
                "servings": (entry.get("servings") or {}).get("planned"),
                # De calorieën per portie (per persoon) en voor die porties samen; None als Mealie ze niet heeft.
                "kcalPerServing": (entry.get("kcal") or {}).get("perServing"),
                "kcalTotal": (entry.get("kcal") or {}).get("total"),
                # Alle voedingswaarden, per portie en voor de geplande porties samen (zout in gram).
                "nutritionPerServing": _nutrition_out(_found(entry.get("nutrition"))),
                "nutritionTotal": _nutrition_out(_found(entry.get("nutritionTotal"))),
                "ingredients": [
                    _text(item.get("display") or item.get("note"))
                    for item in detail.get("recipeIngredient") or []
                    if item.get("display") or item.get("note")
                ],
            }
        )
    # Per dag wat één persoon binnenkrijgt: de som per portie van de maaltijden met een recept. Een notitie telt niet mee;
    # een recept zonder voedingswaarden wel, als `mealsWithoutNutrition`.
    per_day: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not (entry.get("recipe") or entry.get("recipeId")) or not entry.get("date"):
            continue
        day = per_day.setdefault(entry["date"], {"totals": {}, "without": 0})
        found = _found(entry.get("nutrition"))
        if found:
            nutrition.add(day["totals"], found)
        else:
            day["without"] += 1
    days = [
        {"date": date, "perPerson": _nutrition_out(day["totals"]), "mealsWithoutNutrition": day["without"]} for date, day in sorted(per_day.items())
    ]
    return {"from": start.isoformat(), "to": end.isoformat(), "meals": meals, "days": days}


MCP_KCAL_WAIT = 25.0  # seconden die een zoekopdracht op calorieën op de eerste ronde van recipe_nutrition.py wacht


async def tool_search_mealie_recipes(args: dict[str, Any]) -> Any:
    query = _text(args.get("query"), 200)
    limits = recipe_nutrition.bounds(args, mcp=True)
    if not query and not limits:
        raise ToolError("Geef een zoekterm op, of een grens op een voedingswaarde (bijvoorbeeld kcal_max of protein_min)")
    limit = _int_arg(args, "limit", 20, 1, 50)
    if limits:
        data = await recipe_nutrition.search(query, limits, 1, limit, wait=MCP_KCAL_WAIT)
    else:
        data = await mealie.search_recipes(query, 1, limit)
    answer: dict[str, Any] = {
        "total": data["total"],
        "recipes": [
            {
                "slug": r["slug"],
                "name": r["name"],
                "minutes": r["minutes"],
                "portions": r["portions"],
                "kcalPerServing": r.get("kcal"),
                "nutritionPerServing": _nutrition_out(_found(r.get("nutrition"))),
                "tags": r["tags"],
                "url": await mealie.recipe_page_url(r["slug"]),
            }
            for r in data["recipes"]
        ],
    }
    if limits:
        missing = data["withoutValues"]
        answer["withoutValues"] = missing
        answer["withoutKcal"] = missing  # de naam uit 4.4
        if missing:
            answer["note"] = f"{missing} recepten hebben de gevraagde voedingswaarden niet in Mealie en staan er niet bij."
        if data.get("indexing"):
            progress = data["indexing"]
            answer["note"] = (
                f"MealieShopper leest de voedingswaarden van de recepten nog in ({progress['done']} van {progress['total']}); "
                "vraag het over een minuut opnieuw voor de volledige lijst."
            )
    return answer


async def tool_plan_meal(args: dict[str, Any]) -> Any:
    slug = _text(args.get("recipe_slug"), 200)
    title = _text(args.get("title"), mealie.TITLE_MAX)
    if not slug and not title:
        raise ToolError("Geef een recept (recipe_slug, zie search_mealie_recipes) of een titel voor een notitie op")
    if not args.get("date"):
        raise ToolError("Geef een datum op, JJJJ-MM-DD")
    _parse_date(args.get("date"), datetime.date.today())
    values = {"date": args.get("date"), "entryType": args.get("meal") or "dinner", "title": title, "text": _text(args.get("note"), mealie.TEXT_MAX)}
    if slug:
        values["recipeSlug"] = slug
    servings: float | None = None
    if args.get("servings") not in (None, ""):
        if not slug:
            raise ToolError("servings hoort bij een recept (recipe_slug)")
        servings = float(args["servings"])
        base = mealie.recipe_card(await mealie.get_recipe(mealie.valid_slug(slug)))["portions"]
        if not base:
            raise ToolError("Dit recept heeft in Mealie geen aantal porties; plan het zonder servings")
        values["recipeScale"] = servings / base  # Mealie bewaart de porties als schaal van het recept
    entry = await mealie.create_meal_plan_entry(values)
    recipe = entry.get("recipe") or {}
    answer = {
        "id": entry.get("id"),
        "date": entry.get("date"),
        "meal": entry.get("entryType"),
        "recipe": recipe.get("name") or entry.get("title") or "",
        "url": await mealie.recipe_page_url(recipe["slug"]) if recipe.get("slug") else None,
    }
    if servings is not None:
        answer["servings"] = int(servings) if servings.is_integer() else servings
    return answer


async def tool_remove_planned_meal(args: dict[str, Any]) -> Any:
    if args.get("id") in (None, ""):
        raise ToolError("Geef het id van de maaltijd op (zie get_week_menu)")
    return await mealie.delete_meal_plan_entry(args.get("id"))


async def tool_search_recipes(args: dict[str, Any]) -> Any:
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Geef een zoekterm op")
    data = await ah.search_recipes(query, max(0, int(args.get("page") or 0)))
    return {
        "total": data["total"],
        "hasNextPage": data["hasNextPage"],
        "recipes": [
            {
                "title": card["title"],
                "url": f"https://www.ah.nl{card['webPath']}",
                "minutes": card.get("totalTime") or None,
                "servings": card.get("servings"),
            }
            for card in data["recipes"]
        ],
    }


async def tool_saved_recipes(args: dict[str, Any]) -> Any:
    data = await ah_recipes.get()
    try:
        group = ah_recipes.resolve_group(data.get("groups") or [], _text(args.get("group"), 120))
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    recipes = data["recipes"]
    if group is not None:
        by_id = {str(recipe["id"]): recipe for recipe in recipes}
        recipes = [by_id[recipe_id] for recipe_id in group["recipeIds"] if recipe_id in by_id]
    words = _text(args.get("query"), 200).casefold().split()
    recipes = [recipe for recipe in recipes if all(word in str(recipe.get("title") or "").casefold() for word in words)]
    result = {
        "total": len(recipes),
        "syncedAt": data.get("syncedAt"),
        # De voedingswaarden per portie zodra MealieShopper ze bij AH heeft opgehaald (zie ah_recipes.start_fill), anders null.
        "recipes": [
            {"title": r["title"], "url": r["url"], "nutritionPerServing": _nutrition_out(_found(r.get("nutrition")))}
            for r in recipes[:MAX_LIST_ITEMS]
        ],
    }
    if group is not None:
        result["group"] = group["name"]
    return result


async def tool_list_ah_recipe_groups(args: dict[str, Any]) -> Any:
    """De receptgroepen van de bewaarde AH-recepten, uit de lokale kopie. Alleen lezen."""
    data = await ah_recipes.get()
    return {
        "total": data["total"],
        "syncedAt": data.get("syncedAt"),
        "groups": [{"id": g["id"], "name": g["name"], "count": g["count"]} for g in data.get("groups") or []],
    }


async def tool_list_lists(args: dict[str, Any]) -> Any:
    data = await ah_lists.merged_lists()
    return {
        "lists": [
            {
                "id": item["id"],
                "name": item["name"],
                "items": item["itemCount"],
                "synced": item["synced"],
                "syncedAt": item["syncedAt"],
            }
            for item in data["lists"]
        ],
        "ahError": data.get("ahError"),
    }


def _list_item(item: dict[str, Any]) -> dict[str, Any]:
    product = item.get("product") or {}
    return {
        "product": product.get("title") or f"Product {item.get('productId')}",
        "brand": product.get("brand"),
        "size": product.get("unitSize"),
        "price": product.get("price") or None,
        "bonus": bool(product.get("isBonus")),
        "quantity": item.get("quantity"),
        "ahQuantity": item.get("defaultQuantity", item.get("quantity")),
        "url": item.get("url") or product.get("url"),
    }


async def tool_get_list(args: dict[str, Any]) -> Any:
    list_id = _text(args.get("list_id"), 100)
    if not list_id:
        raise ToolError("Geef het id van een lijstje op (zie list_ah_lists)")
    data = await ah_lists.get_snapshot(list_id) or {**await ah.get_favorite_list_items(list_id), "source": "ah"}
    items = data.get("items") or []
    return {
        "name": data.get("name"),
        "source": "lokale kopie" if data.get("source") == "local" else "live van AH",
        "syncedAt": data.get("syncedAt"),
        "items": [_list_item(item) for item in items[:MAX_LIST_ITEMS]],
        "total": len(items),
    }


async def tool_search_list_items(args: dict[str, Any]) -> Any:
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Geef een zoekterm op")
    names = {item["id"]: item["name"] for item in await ah_lists.list_snapshots()}
    found = await ah_lists.search_items(query, limit=10)
    return {"matches": [{"list": names.get(list_id, list_id), "listId": list_id, "products": titles} for list_id, titles in found.items()]}


async def tool_search_products(args: dict[str, Any]) -> Any:
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Geef een zoekterm op")
    limit = max(1, min(10, int(args.get("limit") or 5)))
    return {
        "products": [
            {
                "title": item["title"],
                "brand": item.get("brand"),
                "size": item.get("unitSize"),
                "price": (item.get("price") or {}).get("now"),
                "bonus": item.get("isBonus"),
                "url": ah.product_web_url(item["webshopId"]),
            }
            for item in await prices.recorded("ah", ah.search_products)(query, limit)
        ]
    }


async def _picnic_linked() -> None:
    if not await picnic.configured_auth_key():
        raise ToolError("Picnic is niet gekoppeld. De beheerder koppelt het bij Instellingen, Koppelen, Picnic.")


async def tool_search_picnic_products(args: dict[str, Any]) -> Any:
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Geef een zoekterm op")
    await _picnic_linked()
    limit = max(1, min(10, int(args.get("limit") or 5)))
    return {
        "products": [
            {"title": item["title"], "size": item.get("unitSize"), "price": item.get("price"), "promotion": item.get("isBonus")}
            for item in await prices.recorded("picnic", picnic.search_products)(query, limit)
        ]
    }


async def tool_picnic_basket(args: dict[str, Any]) -> Any:
    await _picnic_linked()
    return await picnic.get_cart()


async def _jumbo_linked() -> None:
    if not await jumbo.configured_refresh_token():
        raise ToolError("Jumbo is niet gekoppeld. De beheerder koppelt het bij Instellingen, Koppelen, Jumbo.")


async def tool_search_jumbo_products(args: dict[str, Any]) -> Any:
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Geef een zoekterm op")
    await _jumbo_linked()
    limit = max(1, min(10, int(args.get("limit") or 5)))
    return {
        "products": [
            {
                "title": item["title"],
                "size": item.get("unitSize"),
                "price": item.get("price"),
                "promotion": item.get("isBonus"),
                "url": item.get("url"),
            }
            for item in await prices.recorded("jumbo", jumbo.search_products)(query, limit)
        ]
    }


async def _resolve_jumbo_list(wanted: Any) -> str:
    """Een lijstje op id of (deel van de) naam; zonder opgave het boodschappenlijstje."""
    text = _text(wanted, 120)
    if not text:
        return jumbo_lists.LIST_ID
    lists = (await jumbo_lists.merged_lists())["lists"]
    exact = [item for item in lists if item["id"] == text or item["id"].upper() == text.upper()]
    if exact:
        return exact[0]["id"]
    words = ah_lists._fold(text).split()
    found = [item for item in lists if all(word in ah_lists._fold(item["name"]) for word in words)]
    if len(found) == 1:
        return found[0]["id"]
    names = ", ".join(f"'{item['name']}'" for item in (found or lists))
    raise ToolError(f"Welk lijstje bedoel je? Kies uit: {names}" if found else f"Geen lijstje met die naam. Kies uit: {names}")


async def tool_list_jumbo_lists(args: dict[str, Any]) -> Any:
    """Alle Jumbo-lijstjes: het boodschappenlijstje, je eigen lijstjes en Favorieten. Alleen lezen."""
    await _jumbo_linked()
    overview = await jumbo_lists.merged_lists()
    return {
        "lists": [
            {
                "id": item["id"],
                "name": item["name"],
                "kind": item["kind"],
                "items": item["itemCount"],
                "synced": item["synced"],
                "syncedAt": item["syncedAt"],
            }
            for item in overview["lists"]
        ],
        "error": overview["storeError"],
    }


async def tool_jumbo_list(args: dict[str, Any]) -> Any:
    """Een Jumbo-lijstje: de lokale kopie als die er is, anders live. Alleen lezen."""
    await _jumbo_linked()
    list_id = await _resolve_jumbo_list(args.get("list"))
    snapshot = await jumbo_lists.get_snapshot(list_id)
    source = "lokale kopie"
    if not snapshot:
        snapshot = jumbo_lists.live_view(await jumbo_lists.fetch_live(list_id))
        source = "live van Jumbo"
    return {
        "name": snapshot["name"],
        "source": source,
        "syncedAt": snapshot.get("syncedAt"),
        "items": [
            {
                "item": (item.get("product") or {}).get("title") or item.get("term"),
                "brand": (item.get("product") or {}).get("brand"),
                "size": (item.get("product") or {}).get("unitSize"),
                "price": (item.get("product") or {}).get("price") or None,
                "quantity": item.get("quantity"),
                "url": item.get("url"),
            }
            for item in snapshot["items"][:MAX_LIST_ITEMS]
        ],
        "total": snapshot["totalSize"],
    }


async def tool_search_jumbo_recipes(args: dict[str, Any]) -> Any:
    """Zoek in de recepten van Jumbo. Alleen lezen."""
    await _jumbo_linked()
    query = _text(args.get("query"), 100)
    if not query:
        raise ToolError("Geef een zoekterm op")
    found = await jumbo_recipes.search(query)
    limit = max(1, min(MAX_LIST_ITEMS, int(args.get("limit") or 10)))
    return {
        "total": found["total"],
        "recipes": [
            {"id": r["id"], "name": r["name"], "minutes": r["minutes"], "portions": r["portions"], "rating": r["rating"], "url": r["url"]}
            for r in found["recipes"][:limit]
        ],
    }


async def tool_list_jumbo_recipe_lists(args: dict[str, Any]) -> Any:
    """Je receptenlijsten bij Jumbo: Favorieten en eigen lijstjes, met aantallen. Alleen lezen."""
    await _jumbo_linked()
    return {"lists": await jumbo_recipes.get_lists()}


async def tool_get_jumbo_recipe_list(args: dict[str, Any]) -> Any:
    """De recepten van een Jumbo-receptenlijst (standaard Favorieten), per pagina. Alleen lezen."""
    await _jumbo_linked()
    try:
        info = await jumbo_recipes.resolve_list(_text(args.get("list"), 120))
        found = await jumbo_recipes.get_recipes_of(info, args.get("page"))
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    return {
        "list": info["name"],
        "total": found["total"],
        "page": found["page"],
        "hasNext": found["hasNext"],
        "recipes": [
            {"id": r["id"], "name": r["name"], "minutes": r["minutes"], "portions": r["portions"], "rating": r["rating"], "url": r["url"]}
            for r in found["recipes"]
        ],
    }


async def tool_get_jumbo_recipe(args: dict[str, Any]) -> Any:
    """Een Jumbo-recept met ingrediënten en bereiding. Alleen lezen; er wordt niets geïmporteerd."""
    await _jumbo_linked()
    try:
        recipe = await jumbo_recipes.get_recipe(_text(args.get("recipe_id"), 30))
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    return {key: recipe[key] for key in ("name", "description", "portions", "minutes", "url", "tip")} | {
        "ingredients": [item["line"] for item in recipe["ingredients"]],
        "steps": recipe["steps"],
    }


async def tool_jumbo_basket(args: dict[str, Any]) -> Any:
    await _jumbo_linked()
    return await jumbo.get_cart()


async def tool_jumbo_open_orders(args: dict[str, Any]) -> Any:
    await _jumbo_linked()
    return {"orders": await jumbo.get_open_orders()}


async def tool_picnic_deliveries(args: dict[str, Any]) -> Any:
    await _picnic_linked()
    return {"deliveries": await picnic.get_deliveries(current_only=bool(args.get("current_only")))}


async def tool_picnic_delivery(args: dict[str, Any]) -> Any:
    await _picnic_linked()
    try:
        found = await picnic.get_delivery(args.get("id"))
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    items = [{"title": i["title"], "size": i.get("unitSize"), "quantity": i["quantity"], "price": i.get("price")} for i in found["items"]]
    return {**{k: v for k, v in found.items() if k != "items"}, "items": items}


async def tool_list_picnic_orders(args: dict[str, Any]) -> Any:
    data = await picnic_orders.list_orders()
    limit = max(1, min(MAX_LIST_ITEMS, int(args.get("limit") or 50)))
    orders = data["orders"]
    return {"note": _copy_note(data["syncedAt"]), "total": len(orders), "orders": orders[:limit]}


async def tool_get_picnic_order(args: dict[str, Any]) -> Any:
    order_id = _text(args.get("order_id"), 80)
    order = await picnic_orders.get_order(order_id) if order_id else None
    if not order:
        raise ToolError("Deze bestelling staat niet in de lokale kopie (zie list_picnic_orders)")
    return order


async def tool_picnic_slots(args: dict[str, Any]) -> Any:
    await _picnic_linked()
    limit = max(1, min(30, int(args.get("limit") or 10)))
    return {"slots": await picnic.get_delivery_slots(limit)}


async def tool_picnic_favorites(args: dict[str, Any]) -> Any:
    await _picnic_linked()
    limit = max(1, min(100, int(args.get("limit") or 50)))
    found = await picnic.get_favorites()
    products = found["products"]
    brief = [{"title": p["title"], "size": p.get("unitSize"), "price": p.get("price"), "promotion": p.get("isBonus")} for p in products[:limit]]
    # Markeert Picnic niet welke producten favoriet zijn, dan geven we er geen terug en zeggen we dat (onlyFavorites false).
    return {"total": len(products), "onlyFavorites": found["filtered"], "products": brief}


async def tool_picnic_recipes(args: dict[str, Any]) -> Any:
    await _picnic_linked()
    source = str(args.get("source") or "saved").strip().lower()
    if source not in picnic_recipes.SOURCES:
        raise ToolError("Kies als bron saved (bewaard), cookbook (het kookboek) of ordered (opnieuw bestellen)")
    limit = max(1, min(100, int(args.get("limit") or 30)))
    recipes = await picnic_recipes.get_recipes(source)
    # Alleen wat een assistent nodig heeft; de afbeeldingsadressen laten we weg.
    brief = [{"id": r["id"], "name": r["name"], "minutes": r["minutes"], "tags": r["tags"]} for r in recipes[:limit]]
    return {"source": source, "total": len(recipes), "recipes": brief}


async def _crisp_linked() -> None:
    if not await crisp.configured_client_id():
        raise ToolError("Crisp is niet gekoppeld. De beheerder koppelt het bij Instellingen, Koppelen, Crisp.")


async def tool_crisp_recipes(args: dict[str, Any]) -> Any:
    await _crisp_linked()
    limit = max(1, min(100, int(args.get("limit") or 30)))
    found = await crisp.get_saved_recipes()
    recipes = found["recipes"]
    # Alleen wat een assistent nodig heeft; de afbeeldingsadressen laten we weg.
    brief = [{"id": r["id"], "name": r["name"], "minutes": r["minutes"], "portions": r["portions"], "tags": r["tags"]} for r in recipes[:limit]]
    return {"source": "saved", "total": len(recipes), "recipes": brief}


_private_host = urls.private_host  # de regel staat in urls.py, gedeeld met POST /api/mealie/import


def _int_arg(args: dict[str, Any], name: str, default: int, low: int, high: int) -> int:
    return max(low, min(high, int(args.get(name) if args.get(name) is not None else default)))


async def tool_review_offer_matches(args: dict[str, Any]) -> Any:
    data = await offers.review_pairs(args.get("store"), _int_arg(args, "limit", 40, 1, 100), _int_arg(args, "offset", 0, 0, 10**6))
    data["hint"] = (
        "Elk paar is een ingrediënt uit een recept en het aanbiedingsproduct waaraan MealieShopper het koppelde. Een koppeling klopt alleen als het "
        "product zelf het ingrediënt is, in dezelfde vorm: geen bereid product (saus, soep, maaltijd) voor een rauw ingrediënt, niet een andere soort, "
        "kleur of keuken, en niet iets waar het ingrediënt slechts in zit. Meld alleen paren waarvan je zeker bent met report_offer_mismatch."
    )
    return data


async def tool_report_offer_mismatch(args: dict[str, Any]) -> Any:
    store, ingredient, offer_id = args.get("store"), args.get("ingredient"), args.get("offer_id")
    if not store or not ingredient or offer_id in (None, ""):
        raise ToolError("Geef store, ingredient en offer_id op")
    if args.get("undo"):
        return {"undone": True, **await offers.undo_mismatch(store, ingredient, offer_id)}
    return {"reported": True, **await offers.report_mismatch(store, ingredient, offer_id, _text(args.get("reason"), 300), source="assistant")}


async def tool_list_offer_mismatches(args: dict[str, Any]) -> Any:
    return await offers.list_mismatches(args.get("store") or None, _int_arg(args, "limit", 100, 1, MAX_LIST_ITEMS))


PRICE_HISTORY_ITEMS = 12  # per product de laatste aanbiedingen, prijsperiodes en aankopen; genoeg voor een oordeel, compact voor de assistent


async def tool_get_price_history(args: dict[str, Any]) -> Any:
    store = args.get("store") or None
    if store is not None and store not in offers.STORES:
        raise ToolError(f"Kies als winkel {', '.join(offers.STORES[:-1])} of {offers.STORES[-1]}")
    data = await prices.history(store, _text(args.get("query"), 200), _int_arg(args, "limit", 10, 1, 50), bought=bool(args.get("bought")))
    keep = PRICE_HISTORY_ITEMS
    return {
        "total": data["total"],
        "products": [
            {
                "store": product["store"],
                "productId": product["productId"],
                "title": product.get("title"),
                "brand": product.get("brand"),
                "size": product.get("unitSize"),
                "onOfferNow": product.get("onOfferNow"),
                "timesOnOffer": product.get("timesOnOffer"),
                "lowestOfferPrice": product.get("lowestPrice"),
                "regularPrice": product.get("regularPrice"),
                "regularPricePerUnit": product.get("regularPerUnit"),
                "lowestRegularPrice": product.get("lowestRegular"),
                "highestRegularPrice": product.get("highestRegular"),
                "timesBought": product.get("timesBought"),
                "lastPaid": product.get("lastPaid"),
                "averagePaid": product.get("averagePaid"),
                "offers": [
                    {
                        "from": e.get("start"),
                        "until": e.get("end"),
                        "ongoing": e.get("open"),
                        "price": e.get("price"),
                        "priceBefore": e.get("priceBefore"),
                        "label": e.get("promoLabel"),
                        "personal": bool(e.get("personal")),
                    }
                    for e in product.get("episodes", [])[-keep:]
                ],
                "regularPrices": product.get("regular", [])[-keep:],
                "observed": product.get("observed", [])[-keep:],
                "purchases": [
                    {"date": p["date"], "pricePerItem": p["price"], "quantity": p["quantity"], "source": p["source"]}
                    for p in product.get("purchases", [])[-keep:]
                ],
            }
            for product in data["products"]
        ],
        "hint": (
            "Prijzen zijn per stuk. regularPrices zijn periodes met dezelfde normale prijs (uit zoekopdrachten, bestellingen en de prijs "
            "vóór een aanbieding); purchases komen uit bestellingen en kassabonnen (op een kassabon is de korting onderaan de bon niet "
            "afgetrokken). Een aanbieding is pas echt voordelig als de actieprijs onder de laagste normale prijs van de laatste weken ligt. "
            "observed bevat waargenomen pakketprijzen met onbekende actiestatus. Die tellen niet als normale prijs. "
            "personal: een persoonlijke aanbieding (de AH Bonus Box), alleen voor de eigenaar en alleen als die haar in de AH-app activeerde."
        ),
    }


async def tool_import_recipe(args: dict[str, Any]) -> Any:
    # Een assistent kan door een tekst op een webpagina op het verkeerde been worden gezet; adressen op
    # je eigen netwerk laten we daarom niet door Mealie ophalen (urls.check_public_url).
    try:
        url = await urls.check_public_url(_text(args.get("url"), 2000))
    except urls.UnsafeUrl as exc:
        raise ToolError(str(exc)) from exc
    slug = await mealie.import_from_url(url)
    return {"slug": slug, "mealieUrl": await mealie.recipe_page_url(slug)}


def _copy_note(synced: str | None) -> str:
    return (
        f"Uit de lokale kopie van {synced[:16].replace('T', ' ')} (UTC)."
        if synced
        else "Nog niet gesynchroniseerd: de kopie is leeg. De eigenaar synchroniseert onder AH Items > Bestellingen."
    )


async def tool_basket(args: dict[str, Any]) -> Any:
    basket = await ah_orders.get_basket()
    return {
        "note": _copy_note(basket["syncedAt"])
        + " Dit is het AH-mandje: de producten die via MealieShopper of de AH-app op de boodschappenlijst staan.",
        **basket,
    }


async def tool_list_orders(args: dict[str, Any]) -> Any:
    data = await ah_orders.list_orders()
    limit = max(1, min(MAX_LIST_ITEMS, int(args.get("limit") or 50)))
    orders = data["orders"]
    return {"note": _copy_note(data["syncedAt"]), "total": len(orders), "orders": orders[:limit]}


async def tool_get_order(args: dict[str, Any]) -> Any:
    try:
        order_id = int(args.get("order_id"))
    except (TypeError, ValueError):
        raise ToolError("Geef het nummer van een bestelling op (zie list_ah_orders)") from None
    order = await ah_orders.get_order(order_id)
    if not order:
        raise ToolError("Deze bestelling staat niet in de lokale kopie")
    return order


async def tool_list_jumbo_orders(args: dict[str, Any]) -> Any:
    data = await jumbo_orders.list_orders()
    limit = max(1, min(MAX_LIST_ITEMS, int(args.get("limit") or 50)))
    orders = data["orders"]
    return {"note": _copy_note(data["syncedAt"]), "total": len(orders), "orders": orders[:limit]}


async def tool_get_jumbo_order(args: dict[str, Any]) -> Any:
    order_id = _text(args.get("order_id"), 30)
    order = await jumbo_orders.get_order(order_id) if order_id else None
    if not order:
        raise ToolError("Deze bestelling staat niet in de lokale kopie (zie list_jumbo_orders)")
    return order


async def tool_list_receipts(args: dict[str, Any]) -> Any:
    data = await ah_orders.list_receipts()
    limit = max(1, min(MAX_LIST_ITEMS, int(args.get("limit") or 50)))
    return {"note": _copy_note(data["syncedAt"]), "total": len(data["receipts"]), "receipts": data["receipts"][:limit]}


async def tool_get_receipt(args: dict[str, Any]) -> Any:
    receipt = await ah_orders.get_receipt(_text(args.get("receipt_id"), 100))
    if not receipt:
        raise ToolError("Deze kassabon staat niet in de lokale kopie (zie list_ah_receipts)")
    return receipt


async def tool_search_purchases(args: dict[str, Any]) -> Any:
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Geef een zoekterm op")
    return await ah_orders.search_purchases(query, limit=max(1, min(MAX_LIST_ITEMS, int(args.get("limit") or 50))))


def _schema(properties: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}

# De grenzen op voedingswaarden voor search_mealie_recipes: <naam>_min en <naam>_max per waarde uit nutrition.FILTERS.
_NUTRITION_WORDS = {
    "kcal": "kcal",
    "protein": "gram eiwit",
    "fat": "gram vet",
    "carbs": "gram koolhydraten",
    "sugar": "gram suikers",
    "fiber": "gram vezels",
    "salt": "gram zout",
}
_NUTRITION_BOUNDS: dict[str, Any] = {
    f"{name}_{side}": {
        "type": "number" if decimals else "integer",
        "minimum": 0,
        "maximum": top,
        "description": f"{'Minimaal' if side == 'min' else 'Maximaal'} aantal {_NUTRITION_WORDS[name]} per persoon (per portie).",
    }
    for name, (_field, top, decimals) in nutrition.FILTERS.items()
    for side in ("min", "max")
}

TOOLS: dict[str, dict[str, Any]] = {
    "get_week_menu": {
        "description": "Het weekmenu uit Mealie: per dag en maaltijd het id, het recept (of de notitie), de porties, de calorieën (kcalPerServing per persoon en kcalTotal voor de porties samen, als Mealie ze heeft), alle voedingswaarden (nutritionPerServing en nutritionTotal: kcal, eiwit, vet, verzadigd vet, koolhydraten, suikers en vezels in gram, zout in gram), de link en de ingrediënten (omgerekend naar de porties uit de planner van Mealie). In days staat per dag wat één persoon binnenkrijgt (perPerson, de som per portie van de maaltijden met een recept) en hoeveel maaltijden geen voedingswaarden hebben. Standaard de huidige week, vanaf de eerste dag van de week die in MealieShopper of Mealie is ingesteld (anders maandag). Plannen gaat met plan_meal, weghalen met remove_planned_meal.",
        "inputSchema": _schema(
            {
                "start_date": {
                    "type": "string",
                    "description": "Eerste dag, JJJJ-MM-DD. Standaard de eerste dag van deze week (zoals ingesteld in MealieShopper of Mealie, anders maandag).",
                },
                "days": {"type": "integer", "minimum": 1, "maximum": 14, "description": "Aantal dagen, standaard 7."},
            }
        ),
        "annotations": {**READ_ONLY, "title": "Weekmenu"},
        "handler": tool_week_menu,
    },
    "search_mealie_recipes": {
        "description": "Zoek in de eigen recepten in Mealie, op een zoekterm en/of op voedingswaarden per persoon (per portie): kcal, eiwit, vet, koolhydraten, suikers en vezels in gram, zout in gram (bijvoorbeeld protein_min 30 en salt_max 1.5). Geeft per recept de slug (nodig voor plan_meal), naam, bereidingstijd, personen, kcal per persoon (kcalPerServing), alle voedingswaarden (nutritionPerServing, als Mealie ze heeft), tags en link. Met een grens vallen recepten zonder die voedingswaarde weg (withoutValues telt ze).",
        "inputSchema": _schema(
            {
                "query": {
                    "type": "string",
                    "description": "Zoekterm, bijvoorbeeld 'curry'. Mag leeg zijn als er een grens op een voedingswaarde is opgegeven.",
                },
                **_NUTRITION_BOUNDS,
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Aantal recepten, standaard 20."},
            },
        ),
        "annotations": {**READ_ONLY, "title": "Recepten in Mealie zoeken"},
        "handler": tool_search_mealie_recipes,
    },
    "plan_meal": {
        "description": "Zet een recept uit Mealie (recipe_slug, zie search_mealie_recipes) of een notitie (title, bijvoorbeeld 'Uit eten') op een dag in het weekmenu van Mealie. Voegt alleen toe; er wordt niets overschreven.",
        "inputSchema": _schema(
            {
                "date": {"type": "string", "description": "De dag, JJJJ-MM-DD."},
                "meal": {
                    "type": "string",
                    "enum": list(mealie.ENTRY_TYPES + mealie.EXTRA_ENTRY_TYPES),
                    "description": "De maaltijd, standaard dinner. snack, drink en dessert pas vanaf Mealie 3.7.",
                },
                "recipe_slug": {"type": "string", "description": "De slug van het recept in Mealie."},
                "servings": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Aantal porties (personen), bijvoorbeeld 2 voor een recept voor 4. Alleen bij een recept, vanaf Mealie 3.29; standaard de porties van het recept.",
                },
                "title": {"type": "string", "description": "Titel van een notitie zonder recept."},
                "note": {"type": "string", "description": "Optionele toelichting."},
            },
            ["date"],
        ),
        "annotations": {"title": "Maaltijd plannen", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
        "handler": tool_plan_meal,
    },
    "remove_planned_meal": {
        "description": "Haal een maaltijd uit het weekmenu van Mealie (het id staat bij get_week_menu). Het recept zelf blijft in Mealie staan.",
        "inputSchema": _schema({"id": {"type": "integer", "minimum": 1, "description": "Het id van de maaltijd uit get_week_menu."}}, ["id"]),
        "annotations": {
            "title": "Maaltijd uit het weekmenu halen",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "handler": tool_remove_planned_meal,
    },
    "search_allerhande_recipes": {
        "description": "Zoek recepten bij Allerhande (Albert Heijn). Geeft titel, link, bereidingstijd en aantal personen. Importeren in Mealie gaat met import_recipe_to_mealie.",
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Zoekterm, bijvoorbeeld 'pasta pesto'."},
                "page": {"type": "integer", "minimum": 0, "description": "Pagina, beginnend bij 0."},
            },
            ["query"],
        ),
        "annotations": {**READ_ONLY, "title": "Allerhande-recepten zoeken"},
        "handler": tool_search_recipes,
    },
    "list_saved_ah_recipes": {
        "description": "De recepten die de eigenaar bij Albert Heijn heeft bewaard, uit de lokale kopie. Optioneel alleen die van één receptgroep (zie list_ah_recipe_groups) en gefilterd op woorden in de titel.",
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Woorden die in de titel moeten staan."},
                "group": {
                    "type": "string",
                    "description": "Id of (deel van) de naam van een receptgroep, bijvoorbeeld 'Taarten'. Standaard alle bewaarde recepten.",
                },
            }
        ),
        "annotations": {**READ_ONLY, "title": "Bewaarde AH-recepten"},
        "handler": tool_saved_recipes,
    },
    "list_ah_recipe_groups": {
        "description": "De receptgroepen van de bewaarde AH-recepten (zoals in de AH-app), met id, naam en aantal recepten, uit de lokale kopie. Gebruik de naam of het id met list_saved_ah_recipes.",
        "inputSchema": _schema(),
        "annotations": {**READ_ONLY, "title": "AH-receptgroepen"},
        "handler": tool_list_ah_recipe_groups,
    },
    "list_ah_lists": {
        "description": "De favoriete AH-lijstjes van de eigenaar, met id, naam en aantal producten. Gebruik het id met get_ah_list.",
        "inputSchema": _schema(),
        "annotations": {**READ_ONLY, "title": "AH-lijstjes"},
        "handler": tool_list_lists,
    },
    "get_ah_list": {
        "description": "De producten in een AH-lijstje, met aantal (en het aantal zoals AH het geeft als de eigenaar dat heeft aangepast), prijs en bonus.",
        "inputSchema": _schema({"list_id": {"type": "string", "description": "Het id uit list_ah_lists."}}, ["list_id"]),
        "annotations": {**READ_ONLY, "title": "AH-lijstje bekijken"},
        "handler": tool_get_list,
    },
    "search_ah_list_items": {
        "description": "In welke gesynchroniseerde AH-lijstjes staat een product? Zoekt op woorden in productnaam of merk.",
        "inputSchema": _schema({"query": {"type": "string", "description": "Bijvoorbeeld 'melk'."}}, ["query"]),
        "annotations": {**READ_ONLY, "title": "Product in lijstjes zoeken"},
        "handler": tool_search_list_items,
    },
    "search_ah_products": {
        "description": "Zoek producten in het assortiment van Albert Heijn: naam, merk, inhoud, prijs en bonus.",
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Productnaam."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Aantal resultaten, standaard 5."},
            },
            ["query"],
        ),
        "annotations": {**READ_ONLY, "title": "AH-producten zoeken"},
        "handler": tool_search_products,
    },
    "search_picnic_products": {
        "description": "Zoek producten in het assortiment van Picnic: naam, inhoud, prijs en of er een aanbieding is. Live opgehaald bij Picnic.",
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Productnaam."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Aantal resultaten, standaard 5."},
            },
            ["query"],
        ),
        "annotations": {**READ_ONLY, "title": "Picnic-producten zoeken"},
        "handler": tool_search_picnic_products,
    },
    "get_picnic_basket": {
        "description": "Het winkelmandje bij Picnic: producten, aantallen en totaal. Live opgehaald; er wordt niets aan veranderd.",
        "inputSchema": _schema(),
        "annotations": {**READ_ONLY, "title": "Picnic-mandje"},
        "handler": tool_picnic_basket,
    },
    "list_picnic_deliveries": {
        "description": "Leveringen van het Picnic-account met status, bezorgvenster en totaal (ook de lopende). Live opgehaald, zonder adres. Voor de bewaarde afgeleverde bestellingen, ook zonder verbinding: list_picnic_orders.",
        "inputSchema": _schema({"current_only": {"type": "boolean", "description": "Alleen de lopende leveringen, standaard alle."}}),
        "annotations": {**READ_ONLY, "title": "Picnic-leveringen"},
        "handler": tool_picnic_deliveries,
    },
    "list_picnic_orders": {
        "description": "Afgeleverde Picnic-bestellingen uit de lokale kopie (werkt ook als Picnic niet bereikbaar is), nieuwste eerst, met dag, bezorgvenster, status en totaal (zonder adres). Gebruik het nummer met get_picnic_order.",
        "inputSchema": _schema(
            {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ITEMS, "description": "Aantal bestellingen, standaard 50."}}
        ),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Picnic-bestellingen"},
        "handler": tool_list_picnic_orders,
    },
    "get_picnic_order": {
        "description": "De producten van één afgeleverde Picnic-bestelling (naam, inhoud, aantal, prijs), uit de lokale kopie.",
        "inputSchema": _schema({"order_id": {"type": "string", "description": "Het nummer uit list_picnic_orders."}}, ["order_id"]),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Picnic-bestelling bekijken"},
        "handler": tool_get_picnic_order,
    },
    "get_picnic_delivery": {
        "description": "Eén Picnic-levering (id uit list_picnic_deliveries) met de producten die erin zaten: naam, inhoud, aantal en prijs. Live opgehaald, zonder adres.",
        "inputSchema": _schema({"id": {"type": "string", "description": "Het id van de levering."}}, required=["id"]),
        "annotations": {**READ_ONLY, "title": "Picnic-levering"},
        "handler": tool_picnic_delivery,
    },
    "list_picnic_delivery_slots": {
        "description": "De eerstvolgende bezorgmomenten van Picnic die nog beschikbaar zijn: begin, einde, uiterste bestelmoment en minimale bestelwaarde. Live opgehaald; er wordt geen moment gekozen of gereserveerd.",
        "inputSchema": _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 30, "description": "Aantal bezorgmomenten, standaard 10."}}),
        "annotations": {**READ_ONLY, "title": "Picnic-bezorgmomenten"},
        "handler": tool_picnic_slots,
    },
    "list_picnic_favorites": {
        "description": "Je favoriete producten bij Picnic (de tab Favorieten in de Picnic-app, alleen de producten die je zelf als favoriet hebt opgeslagen): naam, inhoud, prijs en of er een aanbieding is. Live opgehaald; er wordt niets aan je mandje toegevoegd.",
        "inputSchema": _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Aantal producten, standaard 50."}}),
        "annotations": {**READ_ONLY, "title": "Picnic-favorieten"},
        "handler": tool_picnic_favorites,
    },
    "list_picnic_recipes": {
        "description": "Recepten van Picnic: je bewaarde recepten (saved), het kookboek (cookbook) of recepten die je eerder bestelde (ordered), met id, naam, kooktijd en labels. Live opgehaald; er wordt niets opgeslagen of aan je mandje toegevoegd.",
        "inputSchema": _schema(
            {
                "source": {
                    "type": "string",
                    "enum": ["saved", "cookbook", "ordered"],
                    "description": "saved = Koken > Bewaard (standaard), cookbook = het kookboek, ordered = Opnieuw bestellen.",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Aantal recepten, standaard 30."},
            }
        ),
        "annotations": {**READ_ONLY, "title": "Picnic-recepten"},
        "handler": tool_picnic_recipes,
    },
    "list_crisp_recipes": {
        "description": "Je favoriete recepten bij Crisp (het hartje in de Crisp-app), met id, naam, kooktijd, porties en labels. Live opgehaald; er wordt niets opgeslagen of aan je mandje toegevoegd.",
        "inputSchema": _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Aantal recepten, standaard 30."}}),
        "annotations": {**READ_ONLY, "title": "Crisp-recepten"},
        "handler": tool_crisp_recipes,
    },
    "search_jumbo_products": {
        "description": "Zoek producten in het assortiment van Jumbo: naam, inhoud, prijs, of er een aanbieding is en de link. Live opgehaald bij Jumbo.",
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Productnaam."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Aantal resultaten, standaard 5."},
            },
            ["query"],
        ),
        "annotations": {**READ_ONLY, "title": "Jumbo-producten zoeken"},
        "handler": tool_search_jumbo_products,
    },
    "list_jumbo_lists": {
        "description": "De lijstjes bij Jumbo: het boodschappenlijstje, je eigen lijstjes en Favorieten (naam, soort, aantal producten, of er een lokale kopie van is). Gebruik de naam of het id met get_jumbo_list.",
        "inputSchema": _schema(),
        "annotations": {**READ_ONLY, "title": "Jumbo-lijstjes"},
        "handler": tool_list_jumbo_lists,
    },
    "get_jumbo_list": {
        "description": "De producten van een Jumbo-lijstje (naam, merk, pakmaat, prijs, aantal en link). Zonder opgave het boodschappenlijstje (losse regels). Uit de lokale kopie als die er is, anders live. Er wordt niets aan veranderd.",
        "inputSchema": _schema(
            {
                "list": {
                    "type": "string",
                    "description": "Id of (deel van) de naam van het lijstje, bijvoorbeeld 'Favorieten'. Standaard het boodschappenlijstje.",
                }
            }
        ),
        "annotations": {**READ_ONLY, "title": "Jumbo-lijstje"},
        "handler": tool_jumbo_list,
    },
    "search_jumbo_recipes": {
        "description": "Zoek recepten bij Jumbo (naam, tijd, personen, waardering en link). Live opgehaald. Gebruik het id met get_jumbo_recipe.",
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Zoekterm, bijvoorbeeld 'pasta'."},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ITEMS, "description": "Aantal recepten, standaard 10."},
            },
            ["query"],
        ),
        "annotations": {**READ_ONLY, "title": "Jumbo-recepten zoeken"},
        "handler": tool_search_jumbo_recipes,
    },
    "list_jumbo_recipe_lists": {
        "description": "Je receptenlijsten bij Jumbo: Favorieten en je eigen lijstjes (naam, soort en aantal recepten). Gebruik de naam of het id met get_jumbo_recipe_list.",
        "inputSchema": _schema(),
        "annotations": {**READ_ONLY, "title": "Jumbo-receptenlijsten"},
        "handler": tool_list_jumbo_recipe_lists,
    },
    "get_jumbo_recipe_list": {
        "description": "De recepten van een Jumbo-receptenlijst (naam, tijd, personen, waardering en link), per pagina van 24. Zonder opgave de Favorieten. Live opgehaald. Gebruik het id met get_jumbo_recipe.",
        "inputSchema": _schema(
            {
                "list": {"type": "string", "description": "Id of (deel van) de naam van de lijst, bijvoorbeeld 'Kerst'. Standaard Favorieten."},
                "page": {"type": "integer", "minimum": 1, "description": "Pagina, beginnend bij 1."},
            }
        ),
        "annotations": {**READ_ONLY, "title": "Jumbo-receptenlijst"},
        "handler": tool_get_jumbo_recipe_list,
    },
    "get_jumbo_recipe": {
        "description": "Een Jumbo-recept met ingrediënten en bereiding. Importeren in Mealie doe je in MealieShopper zelf.",
        "inputSchema": _schema({"recipe_id": {"type": "string", "description": "Het id uit search_jumbo_recipes."}}, ["recipe_id"]),
        "annotations": {**READ_ONLY, "title": "Jumbo-recept bekijken"},
        "handler": tool_get_jumbo_recipe,
    },
    "list_jumbo_orders": {
        "description": "Jumbo-bestellingen uit de lokale kopie, nieuwste eerst, met datum, bezorgwijze, status en totaal (zonder adres). Gebruik het nummer met get_jumbo_order.",
        "inputSchema": _schema(
            {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ITEMS, "description": "Aantal bestellingen, standaard 50."}}
        ),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Jumbo-bestellingen"},
        "handler": tool_list_jumbo_orders,
    },
    "get_jumbo_order": {
        "description": "De producten van één Jumbo-bestelling (naam, merk, aantal, bedrag, aanbieding, categorie), uit de lokale kopie.",
        "inputSchema": _schema({"order_id": {"type": "string", "description": "Het nummer uit list_jumbo_orders."}}, ["order_id"]),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Jumbo-bestelling bekijken"},
        "handler": tool_get_jumbo_order,
    },
    "get_jumbo_basket": {
        "description": (
            "Het actieve winkelmandje bij Jumbo: producten, aantallen en totaal. Pas je een open bestelling aan, dan is dat het "
            "mandje van die bestelling (basketType AMENDORDER, amendOrderId). Live opgehaald; er wordt niets aan veranderd."
        ),
        "inputSchema": _schema(),
        "annotations": {**READ_ONLY, "title": "Jumbo-mandje"},
        "handler": tool_jumbo_basket,
    },
    "list_jumbo_open_orders": {
        "description": (
            "De open Jumbo-bestellingen: geplaatst en nog niet bezorgd, de eerstvolgende eerst, met datum, bezorgwijze, status en totaal "
            "(zonder adres). Live opgehaald; er wordt niets aan veranderd."
        ),
        "inputSchema": _schema(),
        "annotations": {**READ_ONLY, "title": "Open Jumbo-bestellingen"},
        "handler": tool_jumbo_open_orders,
    },
    "get_ah_basket": {
        "description": "Het AH-mandje: de producten die via MealieShopper of de AH-app op je Albert Heijn-boodschappenlijst staan (naam en aantal). Uit de lokale kopie, met het tijdstip van de laatste synchronisatie.",
        "inputSchema": _schema(),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "AH-mandje"},
        "handler": tool_basket,
    },
    "list_ah_orders": {
        "description": "AH-bestellingen uit de lokale kopie, open bestellingen eerst en daarna de afgeleverde, met datum, bezorgvenster en totaal. Gebruik het nummer met get_ah_order.",
        "inputSchema": _schema(
            {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ITEMS, "description": "Aantal bestellingen, standaard 50."}}
        ),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "AH-bestellingen"},
        "handler": tool_list_orders,
    },
    "get_ah_order": {
        "description": "De producten van één AH-bestelling (naam, merk, aantal, prijs, bonus, categorie), uit de lokale kopie.",
        "inputSchema": _schema({"order_id": {"type": "integer", "description": "Het nummer uit list_ah_orders."}}, ["order_id"]),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "AH-bestelling bekijken"},
        "handler": tool_get_order,
    },
    "list_ah_receipts": {
        "description": "Kassabonnen van aankopen in de winkel, nieuwste eerst, uit de lokale kopie. Gebruik het id met get_ah_receipt.",
        "inputSchema": _schema(
            {"limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ITEMS, "description": "Aantal bonnen, standaard 50."}}
        ),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Kassabonnen"},
        "handler": tool_list_receipts,
    },
    "get_ah_receipt": {
        "description": "De regels, kortingen en betalingen van één kassabon, uit de lokale kopie.",
        "inputSchema": _schema({"receipt_id": {"type": "string", "description": "Het id uit list_ah_receipts."}}, ["receipt_id"]),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Kassabon bekijken"},
        "handler": tool_get_receipt,
    },
    "search_ah_purchases": {
        "description": "Waar en wanneer kocht de eigenaar een product? Zoekt in alle bewaarde bestellingen en kassabonnen op woorden in de productnaam, ook in de oude bestellingen die uit bevestigingsmails zijn ingelezen (`imported: true`, met het bestelnummer of `dag:<datum>` als id; die staan niet in get_ah_order). Geeft per product de laatste keer, hoe vaak en hoeveel, en de losse aankopen.",
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Bijvoorbeeld 'koffie'."},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ITEMS, "description": "Aantal losse aankopen, standaard 50."},
            },
            ["query"],
        ),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Aankopen doorzoeken"},
        "handler": tool_search_purchases,
    },
    "review_offer_matches": {
        "description": (
            "Koppelingen tussen recept-ingrediënten en producten in de aanbieding van één winkel, om te beoordelen. Geeft unieke paren (ingrediënt + product) "
            "met het aantal recepten waarin ze voorkomen, het vaakst gebruikte eerst. Beoordeel of het product echt het ingrediënt is en meld de foute met "
            "report_offer_mismatch. Gebruik offset om verder te lezen. Al gemelde paren staan er niet meer in."
        ),
        "inputSchema": _schema(
            {
                "store": {"type": "string", "enum": list(offers.STORES), "description": "De winkel waarvan de aanbiedingen worden vergeleken."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Aantal paren, standaard 40."},
                "offset": {"type": "integer", "minimum": 0, "description": "Vanaf welk paar, standaard 0."},
            },
            ["store"],
        ),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Koppelingen met aanbiedingen beoordelen"},
        "handler": tool_review_offer_matches,
    },
    "report_offer_mismatch": {
        "description": (
            "Meld dat een product in de aanbieding niet bij een recept-ingrediënt hoort. De koppeling komt niet meer terug, ook niet bij andere recepten met "
            "hetzelfde hoofdwoord in die winkel; het volgende passende product neemt zijn plaats in. Er wordt niets verwijderd: met undo=true haal je de melding weer weg. "
            "Gebruik ingredient en offer_id uit review_offer_matches."
        ),
        "inputSchema": _schema(
            {
                "store": {"type": "string", "enum": list(offers.STORES), "description": "De winkel van het product."},
                "ingredient": {"type": "string", "description": "De ingrediëntregel, precies zoals in review_offer_matches."},
                "offer_id": {"type": "string", "description": "Het offerId uit review_offer_matches."},
                "reason": {"type": "string", "description": "Korte reden, bijvoorbeeld 'sauzen zijn geen rauw vlees'."},
                "undo": {"type": "boolean", "description": "Trek een eerdere melding in."},
            },
            ["store", "ingredient", "offer_id"],
        ),
        "annotations": {
            "title": "Onjuiste koppeling melden",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "handler": tool_report_offer_mismatch,
    },
    "list_offer_mismatches": {
        "description": "De gemelde onjuiste koppelingen (door de eigenaar met de vlag of door een assistent), de nieuwste eerst, met ingrediënt, product en reden.",
        "inputSchema": _schema(
            {
                "store": {"type": "string", "enum": list(offers.STORES), "description": "Alleen deze winkel; standaard alle."},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ITEMS, "description": "Aantal meldingen, standaard 100."},
            }
        ),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Gemelde koppelingen"},
        "handler": tool_list_offer_mismatches,
    },
    "get_price_history": {
        "description": "De prijsgeschiedenis van producten uit de lokale kopie: wanneer ze in de aanbieding waren en voor welke prijs, de normale prijs door de tijd en wat je betaalde (uit bestellingen en kassabonnen). Handig om te zien of een aanbieding echt voordelig is. Van Lidl en Aldi zijn er alleen aanbiedingen (geen webwinkel).",
        "inputSchema": _schema(
            {
                "query": {
                    "type": "string",
                    "description": "Woorden uit de productnaam en eventueel een maat, bijvoorbeeld 'penne' of 'gehakt 500 gram'. Leeg: de producten met de recentste gegevens.",
                },
                "store": {"type": "string", "enum": list(offers.STORES), "description": "Alleen deze winkel; standaard alle."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Aantal producten, standaard 10."},
                "bought": {"type": "boolean", "description": "Alleen producten die je minstens één keer kocht (uit bestellingen en kassabonnen)."},
            }
        ),
        "annotations": {**READ_ONLY, "openWorldHint": False, "title": "Prijsgeschiedenis"},
        "handler": tool_get_price_history,
    },
    "import_recipe_to_mealie": {
        "description": "Importeer een recept van een webpagina (ook Allerhande) in Mealie. Maakt een nieuw recept aan; er wordt niets overschreven of verwijderd.",
        "inputSchema": _schema({"url": {"type": "string", "description": "De volledige URL van het recept."}}, ["url"]),
        "annotations": {
            "title": "Recept importeren in Mealie",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "handler": tool_import_recipe,
    },
}


def all_tool_descriptors() -> list[dict[str, Any]]:
    """Alle tools die bestaan, ook de uitgezette (voor het instellingenscherm)."""
    return [
        {"name": name, "description": tool["description"], "inputSchema": tool["inputSchema"], "annotations": tool["annotations"]}
        for name, tool in TOOLS.items()
    ]


async def tool_descriptors() -> list[dict[str, Any]]:
    """De tools die een assistent mag gebruiken: alles wat de beheerder niet heeft uitgezet."""
    off = await server_settings.disabled_tools()
    return [tool for tool in all_tool_descriptors() if tool["name"] not in off]


async def call_tool(name: str, arguments: Any) -> dict[str, Any]:
    tool = TOOLS.get(name)
    if not tool:
        raise KeyError(name)
    if name in await server_settings.disabled_tools():
        # Geen protocolfout: het model leest dit en kan de gebruiker vertellen waarom het niet lukt.
        return {"content": [{"type": "text", "text": "Deze tool is door de beheerder van MealieShopper uitgezet."}], "isError": True}
    handler: Callable[[dict[str, Any]], Awaitable[Any]] = tool["handler"]
    try:
        if not isinstance(arguments, dict):
            raise ToolError("arguments moet een object zijn")
        text = json.dumps(await handler(arguments), ensure_ascii=False, indent=1, default=str)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "\n… (ingekort)"
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except ToolError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    except (TypeError, ValueError) as exc:
        return {"content": [{"type": "text", "text": f"Ongeldige invoer: {error_message.shown(exc)}".rstrip(": ")}], "isError": True}
    except Exception as exc:  # noqa: BLE001 - Mealie en AH zijn externe diensten; de AI mag de fout lezen
        return {"content": [{"type": "text", "text": _text(error_message.shown(exc), 500) or "Er ging iets mis"}], "isError": True}


# --- JSON-RPC ------------------------------------------------------------------------------------


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


async def handle_message(message: Any) -> dict[str, Any] | None:
    """Verwerk één JSON-RPC-bericht. None voor een notificatie (geen antwoord)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Ongeldig JSON-RPC-verzoek")
    method = message.get("method")
    request_id = message.get("id")
    if not isinstance(method, str):
        return None if "result" in message or "error" in message else _error(request_id, -32600, "method ontbreekt")
    if "id" not in message:
        return None  # notificatie, zoals notifications/initialized
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(request_id, -32602, "params moet een object zijn")

    if method == "initialize":
        asked = params.get("protocolVersion")
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": asked if asked in SUPPORTED_PROTOCOLS else LATEST_PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "mealieshopper", "title": "MealieShopper", "version": _version()},
                "instructions": (
                    "MealieShopper koppelt Mealie aan Albert Heijn, Picnic en Jumbo. Gebruik de tools om het weekmenu, "
                    "recepten, AH-lijstjes, AH-producten, het AH-mandje, bestellingen en kassabonnen te bekijken "
                    "(die laatste drie komen uit een lokale kopie met een tijdstip), Picnic-producten, -favorieten, -mandje, -leveringen, -bezorgmomenten en -recepten "
                    "en Jumbo-producten, -mandje en open bestellingen live te bekijken en om een recept in Mealie te importeren. "
                    "Het AH-mandje vullen kan niet via deze server, en het Picnic- en Jumbo-mandje ook niet."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": await tool_descriptors()}}
    if method == "tools/call":
        try:
            result = await call_tool(str(params.get("name") or ""), params.get("arguments") or {})
        except KeyError:
            return _error(request_id, -32602, f"Onbekende tool: {params.get('name')}")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    return _error(request_id, -32601, f"Onbekende methode: {method}")


def _version() -> str:
    from . import about

    return about.version()
