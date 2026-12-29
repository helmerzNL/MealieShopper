"""Drank bij het weekmenu (`drinks`): de stijl per gerecht, het product bij AH, de drankbonus, de favorieten, de AI-keuze en de
keuze per recept. Geen test spreekt AH, Mealie of een AI aan: het weekmenu, het zoeken bij AH en de aanbiedingen zijn vervangen.

Gall & Gall heeft geen API en verbiedt het uitlezen van gall.nl; de module mag gall.nl dus nooit noemen als adres (`test_never_gall_nl`)."""

import json
import os
import tempfile
from collections import deque
from pathlib import Path
from typing import Any
from unittest import mock

os.environ["PASSKEY_AUTH_ENABLED"] = "false"

from helpers import AppTestCase  # noqa: E402

from mealieshopper import ah, ah_orders, auth, backup, drinks, mealie, offers, watched_products  # noqa: E402
from mealieshopper.app import create_app  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
URL = "http://mealie.test"


def product(product_id: int, title: str, price: float, bonus: bool = False, size: str = "75 cl") -> dict[str, Any]:
    """Een zoekresultaat zoals `ah.search_products` het geeft."""
    item: dict[str, Any] = {
        "webshopId": str(product_id),
        "title": title,
        "price": {"now": price, "unitSize": size},
        "images": [{"url": f"https://static.ah.nl/{product_id}.jpg"}],
        "brand": None,
        "unitSize": size,
        "isBonus": bonus,
    }
    if bonus:
        item["promo"] = {"label": "2e halve prijs"}
    return item


def entry(day: str, slug: str, name: str, lines: list[str], entry_type: str = "dinner", tags: list[str] | None = None) -> dict[str, Any]:
    """Een maaltijd zoals `mealie.get_meal_plan_with_recipes` hem geeft."""
    return {
        "date": day,
        "entryType": entry_type,
        "recipe": {"slug": slug, "name": name},
        "recipeDetail": {"recipeIngredient": [{"display": line} for line in lines], "tags": [{"name": tag} for tag in tags or []]},
        "recipeUrl": f"{URL}/g/home/r/{slug}",
    }


def offer(product_id: str, title: str, price: float = 5.0, before: float | None = 7.5, category: str = "bier_wijn") -> dict[str, Any]:
    return {
        "id": product_id,
        "title": title,
        "category": category,
        "price": price,
        "priceBefore": before,
        "unitPrice": price,
        "promoLabel": "25% korting",
        "image": "",
        "url": "",
    }


class RulesTest(AppTestCase):
    def test_the_style_follows_the_name_then_what_is_in_it(self):
        cases = [
            ("Zalm uit de oven", None, "white_crisp"),
            ("Salmon with greens", None, "white_crisp"),
            ("Spaghetti bolognese", None, "red_smooth"),
            ("Kip tikka masala", None, "beer_wheat"),
            ("Tomatensoep", None, "white_light"),
            ("Kipfilet met rijst", None, "white_full"),
            ("Stoofvlees", None, "red_full"),
            ("Ovenschotel", {"diet": "", "proteins": ["vis"]}, "white_crisp"),
            ("Ovenschotel", {"diet": "", "proteins": ["vlees"]}, "red_smooth"),
            ("Linzenschotel", {"diet": "veganistisch", "proteins": []}, "rose_dry"),
            ("Iets onbekends", None, "rose_dry"),
        ]
        for title, facts, style in cases:
            with self.subTest(title=title, facts=facts):
                self.assertEqual(drinks.rule_style(title, facts), style)

    def test_pasta_or_pizza_with_fish_gets_no_red_wine(self):
        for title in ("Pasta met zalm", "Spaghetti met garnalen", "Pizza tonijn", "Linguine with shrimp"):
            with self.subTest(title=title):
                self.assertEqual(drinks.rule_style(title), "white_crisp")
        fish_only = {"diet": "pescotarisch", "proteins": ["vis"]}
        self.assertEqual(drinks.rule_style("Pasta della casa", fish_only), "white_crisp", "de naam noemt geen vis, de ingrediënten wel")
        self.assertEqual(drinks.rule_style("Pasta della casa", {"diet": "", "proteins": ["vlees"]}), "red_smooth")
        self.assertEqual(drinks.rule_style("Spaghetti bolognese"), "red_smooth")

    def test_every_wine_and_beer_has_its_alcohol_free_partner_and_a_name(self):
        self.assertEqual(set(drinks.PAIR), set(drinks.WINE))
        self.assertTrue(set(drinks.PAIR.values()) <= set(drinks.ALCOHOL_FREE))
        self.assertEqual(set(drinks.LABELS), set(drinks.WINE) | set(drinks.ALCOHOL_FREE))
        self.assertIn(drinks.DEFAULT_STYLE, drinks.WINE)

    def test_the_facts_come_from_the_tags_and_the_ingredients(self):
        detail = {"recipeIngredient": [{"display": "2 zalmfilets"}, {"display": "citroen"}], "tags": []}
        self.assertEqual(drinks.recipe_facts(detail)["proteins"], ["vis"])
        self.assertEqual(
            drinks.recipe_facts({"recipeIngredient": [{"display": "kipfilet"}], "tags": [{"name": "Vegetarisch"}]})["diet"], "vegetarisch"
        )
        self.assertEqual(drinks.recipe_facts(None), {"diet": "", "proteins": []})


class ProductsTest(AppTestCase):
    def snap(self, *items: dict[str, Any]) -> list[dict[str, Any]]:
        return [watched_products.snapshot("ah", item) for item in items]

    def test_alcohol_free_rose_is_no_tea_or_beer(self):
        found = self.snap(
            product(1, "AH Sparkling Tea rosé 0.0", 2.99),
            product(2, "Amstel Rosé bier 0.0", 1.29),
            product(3, "Provence rosé", 6.99),
            product(4, "Torres Natureo rosé 0.0%", 5.49),
        )
        chosen = drinks.pick(found, drinks.ALCOHOL_FREE["af_rose"], True, set())
        self.assertEqual(chosen["productId"], "4")

    def test_white_alone_does_not_make_wheat_beer_an_alcohol_free_white_wine(self):
        found = self.snap(product(1, "Hoegaarden wit 0.0", 1.49, size="300 ml"), product(2, "Alcoholvrije witte wijn sauvignon blanc", 4.99))
        self.assertEqual(drinks.pick(found, drinks.ALCOHOL_FREE["af_white"], True, set())["productId"], "2")

    def test_sparkling_wine_called_white_is_no_wheat_beer(self):
        # Praktijktest 20 dec 2026: "Viverty Sparkling wit 0.0%" kwam als alcoholvrij witbier bij kip tikka masala.
        found = self.snap(product(1, "Viverty Sparkling wit 0.0%", 3.97, bonus=True), product(2, "Hoegaarden Witbier 0.0", 1.49, size="300 ml"))
        self.assertEqual(drinks.pick(found, drinks.ALCOHOL_FREE["af_wheat"], True, set())["productId"], "2")
        self.assertIsNone(drinks.pick(found[:1], drinks.ALCOHOL_FREE["af_wheat"], True, set()))

    def test_a_red_wine_is_not_white_or_rose(self):
        # Praktijktest 20 dec 2026: bij "rioja" kwam "Marqués de Vitoria White rioja" als volle rode wijn.
        found = self.snap(product(1, "Marqués de Vitoria White rioja", 4.99), product(2, "Marqués de Vitoria Rioja crianza", 6.49))
        self.assertEqual(drinks.pick(found, drinks.WINE["red_full"], False, set())["productId"], "2")
        found = self.snap(product(1, "Merlot rosé", 4.49), product(2, "Chardonnay", 5.99), product(3, "Chardonnay tinto blend", 3.99))
        self.assertEqual(drinks.pick(found, drinks.WINE["white_full"], False, set())["productId"], "2")
        self.assertIsNone(drinks.pick(found[:1], drinks.WINE["red_smooth"], False, set()))

    def test_rosado_is_a_rose(self):
        found = self.snap(product(1, "Torres Natureo rosado 0.0%", 5.49))
        self.assertEqual(drinks.pick(found, drinks.ALCOHOL_FREE["af_rose"], True, set())["productId"], "1")

    async def test_without_an_alcohol_free_wheat_beer_an_alcohol_free_beer(self):
        results = {
            drinks.ALCOHOL_FREE["af_wheat"]["query"]: self.snap(product(1, "Viverty Sparkling wit 0.0%", 3.97)),
            drinks.ALCOHOL_FREE["af_beer"]["query"]: self.snap(product(2, "Heineken 0.0", 1.19, size="330 ml")),
        }
        with mock.patch.object(drinks, "_search", mock.AsyncMock(side_effect=lambda query: results[query])):
            chosen = await drinks._find("af_wheat", drinks.ALCOHOL_FREE["af_wheat"], True, set())
        self.assertEqual((chosen["productId"], chosen["style"]), ("2", "af_beer"))

    def test_a_wine_with_alcohol_is_never_the_alcohol_free_pick_and_the_other_way_round(self):
        found = self.snap(product(1, "Chardonnay", 5.99), product(2, "Chardonnay 0.0 alcoholvrij", 4.99))
        self.assertEqual(drinks.pick(found, drinks.WINE["white_full"], False, set())["productId"], "1")
        self.assertEqual(drinks.pick(found, drinks.ALCOHOL_FREE["af_white"], True, set())["productId"], "2")

    def test_a_zero_after_a_digit_point_or_comma_is_no_alcohol_free(self):
        alcohol_free = ("Heineken 0.0", "Hoegaarden Rosée 0,0", "Torres Natureo rosé 0.0%", "Bavaria 0% wit", "Alcoholvrije rosé", "Amstel Zero")
        with_alcohol = ("Amstel Radler 2.0%", "Grolsch 5,0%", "Huiswijn wit 10.0% vol", "Brand pils 5.0%", "Merlot 13,0%", "Tripel 8.0%")
        for title in alcohol_free:
            with self.subTest(title=title):
                self.assertTrue(drinks.is_alcohol_free(title))
        for title in with_alcohol:
            with self.subTest(title=title):
                self.assertFalse(drinks.is_alcohol_free(title))
                self.assertNotEqual(drinks.drink_kind(title), "alcohol_free")
        found = self.snap(product(1, "Huiswijn wit 10.0% vol", 2.99), product(2, "Alcoholvrije witte wijn sauvignon blanc 0.0%", 4.99))
        self.assertEqual(drinks.pick(found, drinks.ALCOHOL_FREE["af_white"], True, set())["productId"], "2")
        self.assertIsNone(drinks.pick(self.snap(product(1, "Huiswijn wit 10.0% vol", 2.99)), drinks.ALCOHOL_FREE["af_white"], True, set()))

    def test_wine_compares_the_price_per_litre(self):
        found = self.snap(product(1, "Merlot", 2.49, size="0,2 l"), product(2, "Merlot classic", 5.99, size="0,75 l"))
        self.assertEqual(drinks.pick(found, drinks.WINE["red_smooth"], False, set())["productId"], "2", "€ 8,- per liter wint van € 12,45")
        found = self.snap(product(1, "Merlot", 4.99, size="1 l"), product(2, "Merlot classic", 4.49, size="0,75 l"))
        self.assertEqual(drinks.pick(found, drinks.WINE["red_smooth"], False, set())["productId"], "1")
        found = self.snap(product(1, "Merlot", 3.0, size=""), product(2, "Merlot classic", 5.99, size="75 cl"))
        self.assertEqual(drinks.pick(found, drinks.WINE["red_smooth"], False, set())["productId"], "2", "zonder inhoud na de wijnen met literprijs")
        found = self.snap(product(1, "Merlot", 2.49, size="0,2 l", bonus=True), product(2, "Merlot classic", 5.99, size="0,75 l"))
        self.assertEqual(drinks.pick(found, drinks.WINE["red_smooth"], False, set())["productId"], "1", "de bonus gaat nog altijd voor")
        beer = self.snap(product(1, "Heineken 0.0", 1.29, size="330 ml"), product(2, "Heineken 0.0 krat", 14.99, size="24 x 33 cl"))
        self.assertEqual(drinks.pick(beer, drinks.ALCOHOL_FREE["af_beer"], True, set())["productId"], "1", "bier per stuk: geen krat")

    def test_bonus_first_then_the_cheapest(self):
        found = self.snap(product(1, "Merlot", 4.0), product(2, "Merlot reserva", 7.0, bonus=True), product(3, "Merlot classic", 3.5))
        chosen = drinks.pick(found, drinks.WINE["red_smooth"], False, set())
        self.assertEqual((chosen["productId"], chosen["bonus"]), ("2", True))
        chosen = drinks.pick(self.snap(product(1, "Merlot", 4.0), product(3, "Merlot classic", 3.5)), drinks.WINE["red_smooth"], False, {"1"})
        self.assertEqual((chosen["productId"], chosen["bonus"]), ("1", True), "een product in de drankbonus van de week telt ook als bonus")
        self.assertEqual(
            drinks.pick(self.snap(product(1, "Merlot", 4.0), product(3, "Merlot classic", 3.5)), drinks.WINE["red_smooth"], False, set())[
                "productId"
            ],
            "3",
        )
        self.assertIsNone(drinks.pick(self.snap(product(9, "Rioja", 6.0)), drinks.WINE["red_smooth"], False, set()))

    def test_the_kind_of_drink(self):
        cases = {
            "Heineken 0.0": "alcohol_free",
            "Grolsch Premium pilsner": "beer",
            "Hertog Jan Tripel": "beer",
            "Jacob's Creek Merlot": "wine",
            "Freixenet Cava brut": "wine",
            "Hoegaarden Rosée 0,0": "alcohol_free",
            "Coca-Cola Zero": None,
            "AH Halfvolle melk": None,
        }
        for title, kind in cases.items():
            with self.subTest(title=title):
                self.assertEqual(drinks.drink_kind(title), kind)
        self.assertEqual(drinks.drink_kind("Aperol", "bier_wijn"), "other", "een aperitief uit de categorie bier en wijn")

    def test_vinegar_sauerkraut_and_soap_are_no_drinks(self):
        for title in ("AH Rode wijnazijn", "Wijnzuurkool", "Dove rose zeep", "Witte wijnazijn", "Red wine vinegar", "Rode wijnsaus"):
            with self.subTest(title=title):
                self.assertIsNone(drinks.drink_kind(title))
        found = self.snap(product(1, "Dove rose zeep", 1.99, size="100 g"), product(2, "Provence rosé", 6.99))
        self.assertEqual(drinks.pick(found, drinks.WINE["rose_dry"], False, set())["productId"], "2")
        self.assertEqual(drinks.drink_results(self.snap(product(1, "AH Rode wijnazijn", 1.49, size="500 ml")), True), [])

    def test_the_bonus_per_kind_with_favourites_first_and_without_alcohol_only_alcohol_free(self):
        items = [
            offer("1", "Heineken 0.0", 5.0, 7.5),
            offer("2", "Grolsch pilsner krat"),
            offer("3", "Merlot", 4.0, 8.0),
            offer("4", "Chardonnay", 6.0, 6.5),
            offer("5", "Aperol"),
            offer("6", "Bavaria 0.0", 3.0, 3.1),
        ]
        groups = drinks.bonus_groups(items, {"4", "6"}, alcohol=True)
        self.assertEqual(groups["counts"], {"alcohol_free": 2, "wine": 2, "beer": 1, "other": 1})
        self.assertEqual([item["id"] for item in groups["groups"]["wine"]], ["4", "3"], "de favoriet eerst, daarna het grootste voordeel")
        self.assertEqual([item["id"] for item in groups["groups"]["alcohol_free"]], ["6", "1"])
        self.assertTrue(groups["groups"]["wine"][0]["favorite"])
        self.assertEqual(groups["groups"]["wine"][1]["percent"], 50)
        only = drinks.bonus_groups(items, set(), alcohol=False)
        self.assertEqual(list(only["groups"]), ["alcohol_free"])
        self.assertEqual(only["counts"], {"alcohol_free": 2})


class AiTest(AppTestCase):
    def meals(self) -> list[dict[str, Any]]:
        return drinks.meals_of(
            [
                entry("2026-12-21", "zalm", "Zalm", ["2 zalmfilets"]),
                entry("2026-12-22", "stoof", "Stoofvlees", ["1 kg runderlappen"]),
                entry("2026-12-23", "ontbijt", "Yoghurt", ["yoghurt"], entry_type="breakfast"),
            ]
        )

    def test_only_dinner_with_a_recipe_gets_a_drink(self):
        self.assertEqual([meal["slug"] for meal in self.meals()], ["zalm", "stoof"])

    def test_the_payload_has_no_recipe_titles(self):
        payload = json.loads(drinks.ai_payload(self.meals(), "nl"))
        self.assertEqual(payload["language"], "Dutch")
        self.assertEqual([meal["meal"] for meal in payload["meals"]], [1, 2])
        self.assertNotIn("Stoofvlees", json.dumps(payload))
        self.assertEqual(payload["meals"][0]["contains"], ["vis"])

    def test_only_known_styles_and_numbers_and_never_red_wine_with_fish(self):
        meals = self.meals()
        answer = {
            "meals": [
                {"meal": 1, "style": "red_full", "reason": "past"},
                {"meal": 2, "style": "red_full", "reason": "  stevig   bij stoofvlees "},
                {"meal": 3, "style": "white_crisp", "reason": "bestaat niet"},
                {"meal": 2, "style": "white_crisp", "reason": "dubbel"},
                {"meal": 1, "style": "whisky", "reason": "niet in de lijst"},
            ]
        }
        self.assertEqual(drinks.ai_read(answer, meals), {"stoof": ("red_full", "stevig bij stoofvlees")})
        self.assertEqual(drinks.ai_read(None, meals), {})


class SourceTest(AppTestCase):
    def test_never_gall_nl(self):
        source = (ROOT / "mealieshopper" / "drinks.py").read_text(encoding="utf-8")
        self.assertNotRegex(source, r"https?://[^\s\"']*gall\.nl", "de module benadert gall.nl nooit")


class DrinksAppTest(AppTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"MEALIESHOPPER_DATA_DIR": tmp.name, "MEALIESHOPPER_AUTH_SECRET": "test-secret", "MEALIE_URL": URL, "MEALIE_API_TOKEN": "t"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        auth._INITIALIZED = False
        drinks._search_cache.clear()
        self.searches: list[str] = []
        self.loads: list[Any] = []
        self.plan = [
            entry("2026-12-21", "zalm-uit-de-oven", "Zalm uit de oven", ["2 zalmfilets", "citroen"]),
            entry("2026-12-22", "spaghetti-bolognese", "Spaghetti bolognese", ["250 g rundergehakt", "spaghetti"]),
            entry("2026-12-22", "ontbijt", "Yoghurt", ["yoghurt"], entry_type="breakfast"),
        ]
        catalogue = {
            "alcoholvrije witte wijn": [product(11, "AH Sparkling Tea white 0.0", 2.5), product(12, "Alcoholvrije witte wijn sauvignon blanc", 4.99)],
            "alcoholvrije rode wijn": [product(21, "Alcoholvrije rode wijn merlot 0.0", 4.49, bonus=True), product(22, "Merlot", 3.99)],
            "sauvignon blanc": [product(31, "Sauvignon blanc", 6.49)],
            "merlot": [product(41, "Merlot", 3.99)],
        }

        async def search_products(query: str, limit: int = 5) -> list[dict[str, Any]]:
            self.searches.append(query)
            return catalogue.get(query, [])

        async def meal_plan(start: str, end: str) -> list[dict[str, Any]]:
            return self.plan

        async def load(store: str, week: Any = None) -> dict[str, Any]:
            self.loads.append(week)
            items = [offer("12", "Alcoholvrije witte wijn sauvignon blanc", 4.49, 4.99), offer("41", "Merlot", 3.0, 3.99), offer("99", "Grolsch")]
            return {"offers": items, "syncedAt": "2026-12-21T05:00:00+00:00", "week": {"from": "2026-12-21", "until": "2026-12-27"}}

        async def no_wait(seconds: float) -> None:
            return None

        for patch in (
            mock.patch.object(ah, "search_products", search_products),
            mock.patch.object(mealie, "get_meal_plan_with_recipes", meal_plan),
            mock.patch.object(offers, "load", load),
            mock.patch.object(ah_orders, "_wait", no_wait),
            mock.patch.dict(ah_orders._PACE, {"last": float("-inf"), "recent": deque()}),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.client = self.client_for(create_app())

    async def week(self) -> dict[str, Any]:
        response = await self.client.get("/api/drinks/week?start=2026-12-21&end=2026-12-27")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    async def test_off_by_default_nothing_is_asked_and_the_tab_is_hidden(self):
        self.assertEqual(await self.week(), {"enabled": False, "meals": []})
        self.assertEqual((await self.client.get("/api/drinks/bonus?week=2026-12-21")).get_json(), {"enabled": False})
        self.assertEqual((await self.client.get("/api/drinks/favorites?week=2026-12-21")).get_json(), {"enabled": False, "products": []})
        with mock.patch.object(watched_products, "search", mock.AsyncMock(side_effect=AssertionError("geen zoekopdracht"))):
            self.assertEqual((await self.client.get("/api/drinks/search?q=merlot")).get_json(), {"products": []})
        self.assertEqual((self.searches, self.loads), ([], []), "uit: geen zoekopdracht bij AH en geen bonus geladen")
        page = (await self.client.get("/offers/drinks")).get_data(as_text=True)
        self.assertRegex(page, r'data-subtab="offers-drinks"[^>]*\shidden')
        settings = (await self.client.get("/api/server-settings")).get_json()
        self.assertEqual((settings["drinksEnabled"], settings["drinksAlcohol"]), (False, False))
        self.assertEqual((await self.client.put("/api/server-settings", json={"drinksEnabled": "ja"})).status_code, 400)

    async def test_alcohol_free_by_default_with_the_product_at_ah(self):
        saved = (await self.client.put("/api/server-settings", json={"drinksEnabled": True})).get_json()
        self.assertEqual((saved["drinksEnabled"], saved["drinksAlcohol"]), (True, False))
        page = (await self.client.get("/offers/drinks")).get_data(as_text=True)
        self.assertNotRegex(page, r'data-subtab="offers-drinks"[^>]*\shidden')
        data = await self.week()
        self.assertFalse(data["alcohol"])
        self.assertEqual([meal["slug"] for meal in data["meals"]], ["zalm-uit-de-oven", "spaghetti-bolognese"])
        fish, pasta = data["meals"]
        self.assertEqual((fish["style"], fish["alcoholFree"], fish["source"]), ("white_crisp", "af_white", "rule"))
        self.assertEqual(fish["products"]["alcoholFree"]["productId"], "12", "geen Sparkling Tea")
        self.assertTrue(fish["products"]["alcoholFree"]["bonus"], "in de drankbonus van de week")
        self.assertIsNone(fish["products"]["wine"])
        self.assertEqual(pasta["products"]["alcoholFree"]["productId"], "21")
        self.assertEqual(sorted(self.searches), ["alcoholvrije rode wijn", "alcoholvrije witte wijn"], "zonder wijn en bier alleen alcoholvrij")
        await self.week()
        self.assertEqual(len(self.searches), 2, "het zoekresultaat blijft bewaard")

    async def test_with_wine_and_beer_and_your_own_choice(self):
        await self.client.put("/api/server-settings", json={"drinksEnabled": True, "drinksAlcohol": True})
        data = await self.week()
        self.assertEqual(data["meals"][0]["products"]["wine"]["productId"], "31")
        self.assertEqual(data["meals"][1]["products"]["wine"]["productId"], "41")
        response = await self.client.put("/api/drinks/style", json={"recipe": "zalm-uit-de-oven", "style": "red_smooth"})
        self.assertEqual(response.get_json(), {"recipe": "zalm-uit-de-oven", "style": "red_smooth", "alcoholFree": "af_red", "source": "user"})
        fish = (await self.week())["meals"][0]
        self.assertEqual((fish["style"], fish["alcoholFree"], fish["source"]), ("red_smooth", "af_red", "user"))
        await self.client.put("/api/drinks/style", json={"recipe": "zalm-uit-de-oven", "alcoholFree": "sparkling_water"})
        fish = (await self.week())["meals"][0]
        self.assertEqual((fish["style"], fish["alcoholFree"]), ("red_smooth", "sparkling_water"), "alleen het alcoholvrije verandert")
        self.assertEqual((await self.client.put("/api/drinks/style", json={"recipe": "zalm-uit-de-oven", "style": "whisky"})).status_code, 400)
        self.assertEqual((await self.client.put("/api/drinks/style", json={"recipe": "../x", "style": "red_smooth"})).status_code, 400)
        await self.client.put("/api/drinks/style", json={"recipe": "zalm-uit-de-oven"})
        self.assertEqual((await self.week())["meals"][0]["source"], "rule", "leeg: terug naar de regel")

    async def test_only_an_alcohol_free_choice_leaves_the_wine_to_the_rule(self):
        await self.client.put("/api/server-settings", json={"drinksEnabled": True})
        response = await self.client.put("/api/drinks/style", json={"recipe": "spaghetti-bolognese", "alcoholFree": "sparkling_water"})
        self.assertEqual(response.get_json(), {"recipe": "spaghetti-bolognese", "style": None, "alcoholFree": "sparkling_water", "source": "user"})
        await self.client.put("/api/server-settings", json={"drinksAlcohol": True})
        pasta = (await self.week())["meals"][1]
        self.assertEqual(pasta["slug"], "spaghetti-bolognese")
        self.assertEqual(
            (pasta["style"], pasta["alcoholFree"], pasta["source"]), ("red_smooth", "sparkling_water", "user"), "de wijn van de regel, geen rosé"
        )
        self.assertEqual(pasta["products"]["wine"]["productId"], "41")

    async def test_the_bonus_and_the_favourites(self):
        await self.client.put("/api/server-settings", json={"drinksEnabled": True})
        bonus = (await self.client.get("/api/drinks/bonus?week=2026-12-21")).get_json()
        self.assertEqual(list(bonus["groups"]), ["alcohol_free"])
        self.assertEqual([item["id"] for item in bonus["groups"]["alcohol_free"]], ["12"])
        async with watched_products._connect() as conn:
            for product_id, title in (("12", "Alcoholvrije witte wijn sauvignon blanc"), ("41", "Merlot"), ("7", "AH Halfvolle melk")):
                await conn.execute(
                    "INSERT INTO watched_products (store, product_id, title, added_at) VALUES ('ah', ?, ?, '2026-12-20T10:00:00+00:00')",
                    (product_id, title),
                )
            await conn.commit()
        favorites = (await self.client.get("/api/drinks/favorites?week=2026-12-21")).get_json()
        self.assertEqual(
            [(item["productId"], item["inBonus"]) for item in favorites["products"]], [("12", True)], "geen melk, en zonder wijn geen merlot"
        )
        await self.client.put("/api/server-settings", json={"drinksAlcohol": True})
        favorites = (await self.client.get("/api/drinks/favorites?week=2026-12-21")).get_json()
        self.assertEqual([item["productId"] for item in favorites["products"]], ["12", "41"])
        bonus = (await self.client.get("/api/drinks/bonus?week=2026-12-21")).get_json()
        self.assertTrue(bonus["groups"]["alcohol_free"][0]["favorite"])

    async def test_searching_shows_only_drinks(self):
        await self.client.put("/api/server-settings", json={"drinksEnabled": True, "drinksAlcohol": True})
        with mock.patch.object(
            watched_products,
            "search",
            mock.AsyncMock(
                return_value={
                    "products": [
                        {"productId": "41", "title": "Merlot", "price": 3.99},
                        {"productId": "7", "title": "AH Halfvolle melk", "price": 1.09},
                    ]
                }
            ),
        ):
            found = (await self.client.get("/api/drinks/search?q=merlot")).get_json()
        self.assertEqual([(item["productId"], item["kind"]) for item in found["products"]], [("41", "wine")])

    async def test_the_ai_is_for_the_admin_and_only_on_a_button(self):
        self.assertIn("/api/drinks/ai", auth.ADMIN_PATHS)
        await self.client.put("/api/server-settings", json={"drinksEnabled": True})
        response = await self.client.post("/api/drinks/ai", json={"start": "2026-12-21", "end": "2026-12-27"})
        self.assertEqual(response.status_code, 400, "zonder sleutel")
        answer = {"meals": [{"meal": 1, "style": "white_light", "reason": "licht en fris"}]}
        with (
            mock.patch.object(drinks.ai_review, "active_provider", mock.AsyncMock(return_value="anthropic")),
            mock.patch.object(drinks.ai_review, "api_key", mock.AsyncMock(return_value=("k", "app"))),
            mock.patch.object(drinks.ai_review, "_call", mock.AsyncMock(return_value=(answer, 42))) as call,
        ):
            result = (await self.client.post("/api/drinks/ai", json={"start": "2026-12-21", "end": "2026-12-27"})).get_json()
        self.assertEqual(result, {"chosen": 1, "meals": 2, "tokens": 42})
        self.assertNotIn("Zalm uit de oven", call.call_args.args[4], "geen recepttitels naar de AI")
        fish = (await self.week())["meals"][0]
        self.assertEqual((fish["style"], fish["alcoholFree"], fish["source"], fish["reason"]), ("white_light", "af_white", "ai", "licht en fris"))

    async def test_the_choices_are_in_the_backup(self):
        self.assertIn("drink_styles", backup.DATA_TABLES)
        self.assertEqual(backup.PARTS["drinks"], ("drink_styles",))
        self.assertIn(drinks.SETTING_ENABLED, backup.PLAIN_SETTINGS)
        self.assertIn(drinks.SETTING_ALCOHOL, backup.PLAIN_SETTINGS)
