import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("MEALIESHOPPER_DATA_DIR", tempfile.mkdtemp())

import httpx
import pytest
from helpers import AppTestCase, db, run, served, settle_audit  # noqa: E402

from mealieshopper import audit, auth, hellofresh, marleyspoon, mealie  # noqa: E402
from mealieshopper.app import create_app  # noqa: E402

SLUG = "710152-bulgurbowl-met-kikkererwten-en-bloemkool-met-tahin-granaatappel-en-amandelen"
SLUG_B = "710142-butter-chicken-gehaktballen-met-jasmijnrijst-en-komkommersalade"


def recipe(slug, title, **extra):
    data = {
        "id": 1,
        "slug": slug,
        "title": title,
        "subtitle": "met tahin en amandelen",
        "recipeServingTime": "30-40 minuten",
        "category": {"displayText": "vegetarisch"},
        "image": {"url": "https://marleyspoon.com/media/recipes/383922/main_photos/medium/bowl.jpeg"},
    }
    data.update(extra)
    return data


TOKEN = "eyJ" + "a" * 60
DETAIL = {
    "id": 710152,
    "title": "Bulgurbowl met kikkererwten",
    "subtitle": "met tahin",
    "description": "Alles uit __één__ kom.",
    "duration": {"from": 20, "to": 30, "unit": "minuten"},
    "image": {"url": "https://marleyspoon.com/media/recipes/1/large/a.jpeg"},
    "nutritionalInformation": [
        {"key": "energy_kcal", "perPortion": 945.0},
        {"key": "total_fat", "perPortion": 44.5},
        {"key": "sodium", "perPortion": 145.5},
        {"key": "salt", "perPortion": 1.0},
        {"key": "fiber", "perPortion": None},
    ],
    "shippedIngredients": [{"nameWithQuantity": "150g bulgur"}, {"nameWithQuantity": "1 kleine bloemkool"}],
    "assumedIngredients": [{"name": "peper en zout"}],
    "steps": [{"title": "Bulgur koken", "description": "Voeg de __bulgur__ toe.\nRoer door."}, {"title": "", "description": "Serveren."}],
}


# Het recept zoals de receptpagina van de Next.js-site het meegeeft (sinds november 2026): de vorm van DETAIL, met de slug
# en zonder `duration`, maar met de tijd als tekst.
PAGE_DETAIL = {
    "id": 710152,
    "rootId": 59133,
    "slug": SLUG,
    "title": "Bulgurbowl met kikkererwten",
    "subtitle": "met tahin",
    "description": "Alles uit __één__ kom.",
    "recipeServingTime": "30-40 minuten",
    "image": {"url": "https://marleyspoon.com/media/recipes/1/large/a.jpeg", "alt": None},
    "chef": {"name": "Matthias"},
    "utensils": [{"name": "oven"}],
    "nutritionalInformation": [
        {"name": "Kilocalorieën", "key": "energy_kcal", "perPortion": 945, "unit": "kcal"},
        {"name": "Vetten", "key": "total_fat", "perPortion": 44.5, "unit": "g"},
    ],
    "shippedIngredients": [{"name": "150g bulgur", "nameWithQuantity": "150g bulgur", "image": {"url": "https://x/b.jpeg", "alt": None}}],
    "assumedIngredients": [{"name": "peper en zout"}],
    "steps": [{"title": "Bulgur koken", "description": "Voeg de __bulgur__ toe.\nRoer door.", "image": {"url": "https://x/s.jpeg"}}],
}


def next_page(*recipes, texts=None, size=50):
    """Een receptpagina van de Next.js-site: de gegevens van de pagina in stukjes van `size` tekens, met een rij zonder nummer
    (`:HL`), lange teksten in eigen rijen (`nummer:T<lengte in bytes>,<tekst>`) en per recept een rij met een verwijzing erheen."""
    rows = ['1:"$Sreact.fragment"\n', ':HL["/public-pages/_next/static/chunks/a.css","style"]\n']
    rows += [f"{number}:T{len(text.encode()):x},{text}" for number, text in (texts or {}).items()]
    for number, item in enumerate(recipes, start=0x23):
        rows.append(f"{number:x}:" + json.dumps(["$", "$L27", None, {"recipe": item}], ensure_ascii=False) + "\n")
        rows.append(f'{number + 1:x}:["$","$L2c",null,{{"ingredients":"${number:x}:props:recipe:shippedIngredients"}}]\n')
    stream = "".join(rows)
    scripts = "".join(f"<script>self.__next_f.push([1,{json.dumps(stream[i : i + size])}])</script>" for i in range(0, len(stream), size))
    return httpx.Response(200, text=f"<html><script>(self.__next_f=self.__next_f||[]).push([0])</script>{scripts}</html>")


def foreign(url):
    """Een antwoord dat ons naar een ander adres stuurt (Marley Spoon volgt geen redirects)."""
    return httpx.Response(302, headers={"Location": url})


def page(token=TOKEN, url=None):
    if url:
        return foreign(url)
    return httpx.Response(
        200, text=f'<script>gon.current_brand="ms";gon.api_token="{token}";gon.api_host="x";</script>' if token else "<html></html>"
    )


def detail_requests(recipe=DETAIL):
    """Eerst de receptpagina (voor het token), dan het receptdetail."""
    return [page(), answer(None, body={"data": {"recipe": recipe}}, url=marleyspoon.API_AUTH)]


def answer(recipes, start="2026-10-26", status=200, url=marleyspoon.API, body=None):
    if "api.marleyspoon.com" not in url:
        return foreign(url)
    return httpx.Response(status, json=body if body is not None else {"data": {"menu": [{"startOfWeek": start, "recipes": recipes}]}})


class TempDataDirTest(AppTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"MEALIESHOPPER_DATA_DIR": tmp.name, "PASSKEY_AUTH_ENABLED": "false"})
        patcher.start()
        self.addCleanup(patcher.stop)
        run(auth.init_db())
        gap = mock.patch.object(marleyspoon, "MIN_GAP", 0)
        gap.start()
        self.addCleanup(gap.stop)


class SearchLoadTest(TempDataDirTest):
    def starts(self, ask):
        return [json.loads(call.request.content)["variables"]["startDate"] for call in ask.calls]

    def test_search_with_load_fetches_the_coming_weeks_once_and_finds_in_them(self):
        replies = [answer([recipe(SLUG, "Bulgurbowl")], start=day) for day in ("2026-10-26", "2026-11-02", "2026-11-09", "2026-11-16")]
        with mock.patch.object(hellofresh, "date", wraps=hellofresh.date) as fake:
            fake.today.return_value = hellofresh.date(2026, 10, 27)
            with served(side_effect=replies) as ask:
                found = run(marleyspoon.search("bulgur", load=4))
            self.assertEqual(self.starts(ask), ["2026-10-26", "2026-11-02", "2026-11-09", "2026-11-16"])
            self.assertEqual((found["weeks"], found["total"]), (4, 1))
            with served(side_effect=AssertionError("uit de kopie")):
                self.assertEqual(run(marleyspoon.search("bulgur", load=4))["total"], 1)

    def test_search_without_load_asks_marley_spoon_nothing(self):
        with served(side_effect=AssertionError("geen verzoek")):
            self.assertEqual(run(marleyspoon.search("bulgur"))["total"], 0)

    def test_a_week_that_fails_is_skipped_and_all_failing_is_an_error_only_without_a_copy(self):
        replies = [answer([], status=500), answer([recipe(SLUG, "Bulgurbowl")], start="2026-11-02"), answer([], status=500), answer([], status=500)]
        with mock.patch.object(hellofresh, "date", wraps=hellofresh.date) as fake:
            fake.today.return_value = hellofresh.date(2026, 10, 27)
            with served(side_effect=replies):
                self.assertEqual(run(marleyspoon.search("bulgur", load=4))["total"], 1)
            with db(marleyspoon) as conn:
                conn.execute("DELETE FROM marleyspoon_menus")
            with served(return_value=answer([], status=500)):
                with self.assertRaises(marleyspoon.MarleySpoonError):
                    run(marleyspoon.search("bulgur", load=2))

    async def test_the_search_route_limits_load_and_the_detail_route_has_the_shape_of_the_other_stores(self):
        client = self.client_for(create_app())
        with mock.patch.object(marleyspoon, "search", new_callable=mock.AsyncMock, return_value={"weeks": 0, "total": 0, "recipes": []}) as search:
            for raw, expected in (("4", 4), ("99", 4), ("-3", 0), ("x", 0), (None, 0)):
                await client.get("/api/marleyspoon/search?q=a" + (f"&load={raw}" if raw is not None else ""))
                self.assertEqual(search.call_args.kwargs["load"], expected, raw)
        with served(side_effect=detail_requests()):
            body = (await client.get(f"/api/marleyspoon/recipes/{SLUG}")).get_json()
        self.assertEqual((body["id"], body["portions"], body["url"]), (SLUG, "2", f"https://marleyspoon.nl/menu/{SLUG}"))
        self.assertEqual(
            body["nutrition"],
            [
                {"key": "calories", "quantity": 945, "unit": "kcal"},
                {"key": "fatContent", "quantity": 44.5, "unit": "g"},
                {"key": "sodiumContent", "quantity": 145.5, "unit": "mg"},
            ],
        )
        self.assertEqual(body["ingredients"][0], {"line": "150g bulgur"})
        self.assertEqual(body["steps"][0], "Bulgur koken: Voeg de bulgur toe.\nRoer door.")
        with served(side_effect=AssertionError("geen verzoek")):
            self.assertEqual((await client.get("/api/marleyspoon/recipes/zonder-id")).status_code, 400)


class RecipeTest(TempDataDirTest):
    def test_the_recipe_is_asked_with_the_token_of_its_page_and_nothing_is_written(self):
        with served(side_effect=detail_requests()) as ask:
            recipe = run(marleyspoon.get_recipe(SLUG))
        page_call, detail_call = [call.request for call in ask.calls]
        self.assertEqual((page_call.method, str(page_call.url)), ("GET", f"https://marleyspoon.nl/menu/{SLUG}"))
        self.assertNotIn("Authorization", page_call.headers)
        self.assertEqual((detail_call.method, str(detail_call.url)), ("POST", "https://api.marleyspoon.com/graphql"))
        self.assertEqual(detail_call.headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(json.loads(detail_call.content)["variables"], {"recipeId": "710152"})
        self.assertEqual(recipe["ingredients"], ["150g bulgur", "1 kleine bloemkool", "peper en zout"])
        self.assertEqual(recipe["steps"], ["Bulgur koken: Voeg de bulgur toe.\nRoer door.", "Serveren."])
        self.assertEqual(
            (recipe["name"], recipe["minutes"], recipe["portions"], recipe["description"]),
            ("Bulgurbowl met kikkererwten met tahin", 30, "2", "Alles uit één kom."),
        )
        self.assertEqual(recipe["nutrition"], {"calories": "945 kcal", "fatContent": "44.5 g", "sodiumContent": "145.5 mg"})

    def test_the_recipe_becomes_a_schema_org_recipe_for_mealie(self):
        with served(side_effect=detail_requests()):
            recipe = run(marleyspoon.get_recipe(SLUG))
        data = marleyspoon.jsonld(recipe)
        self.assertEqual(
            (data["@type"], data["url"], data["recipeYield"], data["totalTime"]), ("Recipe", f"https://marleyspoon.nl/menu/{SLUG}", "2", "PT30M")
        )
        self.assertEqual(data["nutrition"]["calories"], "945 kcal")
        self.assertEqual(data["image"], ["https://marleyspoon.com/media/recipes/1/large/a.jpeg"])
        minimal = marleyspoon.jsonld(recipe, minimal=True)
        self.assertNotIn("image", minimal)
        self.assertNotIn("nutrition", minimal)
        self.assertNotIn(TOKEN, json.dumps(data))

    def test_the_recipe_comes_from_its_page_in_one_request_and_nothing_is_written(self):
        # De Next.js-site (sinds november 2026) zet het recept in de pagina zelf; een bezoekerstoken is er niet meer (#350).
        with served(side_effect=[next_page(PAGE_DETAIL)]) as ask:
            recipe = run(marleyspoon.get_recipe(SLUG))
        [call] = [call.request for call in ask.calls]
        self.assertEqual((call.method, str(call.url)), ("GET", f"https://marleyspoon.nl/menu/{SLUG}"))
        self.assertNotIn("Authorization", call.headers)
        self.assertEqual(recipe["ingredients"], ["150g bulgur", "peper en zout"])
        self.assertEqual(recipe["steps"], ["Bulgur koken: Voeg de bulgur toe.\nRoer door."])
        self.assertEqual(
            (recipe["name"], recipe["minutes"], recipe["portions"], recipe["description"]),
            ("Bulgurbowl met kikkererwten met tahin", 40, "2", "Alles uit één kom."),  # 40: de bovengrens van 30-40 minuten
        )
        self.assertEqual(recipe["nutrition"], {"calories": "945 kcal", "fatContent": "44.5 g"})
        self.assertEqual(recipe["image"], "https://marleyspoon.com/media/recipes/1/large/a.jpeg")
        self.assertEqual(marleyspoon.jsonld(recipe)["totalTime"], "PT40M")

    def test_a_long_text_in_its_own_row_and_a_dollar_are_read_as_meant(self):
        long = "Een lange beschrijving met é en ✓. " * 40  # Next.js zet een lange tekst in een eigen rij, de lengte in bytes
        item = {**PAGE_DETAIL, "description": "$1a", "subtitle": "$undefined", "steps": [{"title": "$$5 korting", "description": "$1b"}]}
        with served(side_effect=[next_page(item, texts={"1a": long, "1b": "Roer\ndoor."}, size=7)]):
            recipe = run(marleyspoon.get_recipe(SLUG))
        self.assertEqual(recipe["description"], long.strip())
        self.assertEqual(recipe["name"], "Bulgurbowl met kikkererwten")  # `$undefined` is geen ondertitel
        self.assertEqual(recipe["steps"], ["$5 korting: Roer\ndoor."])  # `$$` is een tekst die met een dollar begint

    def test_only_the_recipe_of_this_key_counts(self):
        other = {**PAGE_DETAIL, "id": 1, "slug": "1-iets-anders", "title": "Iets anders"}
        with served(side_effect=[next_page(other, PAGE_DETAIL)]):
            self.assertEqual(run(marleyspoon.get_recipe(SLUG))["name"], "Bulgurbowl met kikkererwten met tahin")
        with served(side_effect=[next_page(other)]):  # alleen een ander recept en geen token: niet gokken
            with self.assertRaises(marleyspoon.MarleySpoonError):
                run(marleyspoon.get_recipe(SLUG))
        for broken in ('<script>self.__next_f.push([1,"23:[{\\"shippedIngredients\\":"])</script>', '<script>self.__next_f.push([1,"x"])</script>'):
            with served(side_effect=[httpx.Response(200, text=broken)]):
                with self.assertRaises(marleyspoon.MarleySpoonError, msg=broken):
                    run(marleyspoon.get_recipe(SLUG))

    def test_a_page_without_a_token_or_a_foreign_redirect_is_refused(self):
        for first in (page(token=""), page(url="https://evil.example/x")):
            with served(side_effect=[first]):
                with self.assertRaises(marleyspoon.MarleySpoonError):
                    run(marleyspoon.get_recipe(SLUG))

    def test_a_recipe_that_is_gone_or_in_another_shape_is_not_guessed_at(self):
        with served(side_effect=detail_requests(recipe=None)):
            with self.assertRaises(ValueError):
                run(marleyspoon.get_recipe(SLUG))
        with served(side_effect=[page(), answer(None, body={"errors": [{"message": "x"}]})]):
            with self.assertRaises(marleyspoon.MarleySpoonError):
                run(marleyspoon.get_recipe(SLUG))
        with served(side_effect=detail_requests(recipe={**DETAIL, "shippedIngredients": [], "assumedIngredients": [], "steps": []})):
            with self.assertRaises(marleyspoon.MarleySpoonError):
                marleyspoon.jsonld(run(marleyspoon.get_recipe(SLUG)))

    def test_only_a_key_of_our_own_shape_is_ever_requested(self):
        with served(side_effect=AssertionError("geen verzoek")):
            for key in ("zonder-id", "../710152-x", "710152", "", None):
                with self.assertRaises(ValueError, msg=key):
                    run(marleyspoon.get_recipe(key))


class HelperTest(AppTestCase):
    def test_a_range_of_minutes_becomes_its_upper_bound(self):
        self.assertEqual(
            [marleyspoon.minutes(v) for v in ("30-40 minuten", "20-30 minuten", "45 minuten", "", None, "snel")], [40, 30, 45, None, None, None]
        )

    def test_the_key_is_the_slug_with_its_id(self):
        self.assertEqual(marleyspoon.recipe_key(SLUG), SLUG)
        for key in ("zonder-id", "../710152-x", "710152-x/y", "710152-X", "", None):
            self.assertIsNone(marleyspoon.recipe_key(key), key)

    def test_summary_needs_a_title_and_a_slug(self):
        card = marleyspoon.summary(recipe(SLUG, "Bulgurbowl"))
        self.assertEqual(
            (card["key"], card["name"], card["headline"], card["minutes"], card["label"]),
            (SLUG, "Bulgurbowl", "met tahin en amandelen", 40, "vegetarisch"),
        )
        self.assertEqual(card["url"], f"https://marleyspoon.nl/menu/{SLUG}")
        self.assertTrue(card["image"].startswith("https://marleyspoon.com/"))
        self.assertIsNone(marleyspoon.summary(recipe(SLUG, "")))
        self.assertIsNone(marleyspoon.summary(recipe("zonder-id", "Naam")))

    def test_an_image_that_is_not_https_is_left_out(self):
        self.assertEqual(marleyspoon.summary(recipe(SLUG, "A", image={"url": "http://x.example/a.jpg"}))["image"], "")
        self.assertEqual(marleyspoon.summary(recipe(SLUG, "A", image=None))["image"], "")


class MenuTest(TempDataDirTest):
    def test_the_menu_is_asked_for_one_week_and_kept_with_a_time(self):
        with served(return_value=answer([recipe(SLUG, "Bulgurbowl"), recipe(SLUG, "Dubbel"), recipe(SLUG_B, "Butter chicken")])) as post:
            menu = run(marleyspoon.get_menu("2026-W44"))
        sent = json.loads(post.calls.last.request.content)["variables"]
        self.assertEqual((sent["country"], sent["brand"], sent["startDate"]), ("NL", "MS", "2026-10-26"))
        self.assertEqual((post.calls.last.request.method, str(post.calls.last.request.url)), ("POST", "https://api.marleyspoon.com/public/graphql"))
        self.assertNotIn("Authorization", post.calls.last.request.headers, "het menu vraagt geen token")
        self.assertIn("MealieShopper/", post.calls.last.request.headers["User-Agent"])
        self.assertEqual(post.calls.last.request.headers["Accept-Language"], "nl-NL,nl;q=0.9")
        self.assertEqual([r["key"] for r in menu["recipes"]], [SLUG, SLUG_B], "een recept staat één keer in het menu")
        self.assertEqual((menu["week"], menu["previous"], menu["next"]), ("2026-W44", "2026-W43", "2026-W45"))
        with served(side_effect=AssertionError("uit de kopie")):
            self.assertEqual(run(marleyspoon.get_menu("2026-W44"))["recipes"], menu["recipes"])

    def test_a_stale_copy_or_a_refresh_asks_marley_spoon_again(self):
        with served(return_value=answer([recipe(SLUG, "Oud")])):
            run(marleyspoon.get_menu("2026-W44"))
        with served(return_value=answer([recipe(SLUG, "Nieuw")])) as post:
            self.assertEqual(run(marleyspoon.get_menu("2026-W44", refresh=True))["recipes"][0]["name"], "Nieuw")
        self.assertEqual(post.call_count, 1)
        old = (datetime.now(timezone.utc) - marleyspoon.MENU_TTL - timedelta(minutes=1)).isoformat(timespec="seconds")
        with db(marleyspoon) as conn:
            conn.execute("UPDATE marleyspoon_menus SET fetched_at = ?", (old,))
        with served(return_value=answer([recipe(SLUG, "Nieuwst")])) as post:
            self.assertEqual(run(marleyspoon.get_menu("2026-W44"))["recipes"][0]["name"], "Nieuwst")
        self.assertEqual(post.call_count, 1)

    def test_an_older_copy_is_better_than_nothing_when_marley_spoon_fails(self):
        with served(return_value=answer([recipe(SLUG, "Oud")])):
            run(marleyspoon.get_menu("2026-W44"))
        with served(return_value=answer([], status=500)):
            self.assertEqual(run(marleyspoon.get_menu("2026-W44", refresh=True))["recipes"][0]["name"], "Oud")
        with served(return_value=answer([], status=500)):
            with self.assertRaises(marleyspoon.MarleySpoonError):
                run(marleyspoon.get_menu("2026-W45"))

    def test_a_week_without_a_menu_is_empty_and_not_kept(self):
        with served(return_value=answer([], body={"data": {"menu": []}})):
            self.assertEqual(run(marleyspoon.get_menu("2027-W20"))["recipes"], [])
        self.assertIsNone(run(marleyspoon._stored("2027-W20")))

    def test_the_menu_of_another_week_is_never_shown_under_this_one(self):
        with served(return_value=answer([recipe(SLUG, "Andere week")], start="2026-11-02")):
            self.assertEqual(run(marleyspoon.get_menu("2026-W44"))["recipes"], [])

    def test_a_foreign_redirect_an_error_and_another_format_are_refused(self):
        for reply in (
            answer([], url="https://evil.example/graphql"),
            answer([], status=403),
            answer([], body={"errors": [{"message": "nope"}]}),
            answer([], body={"data": {"menu": {}}}),
            answer([], body=["x"]),
        ):
            with served(return_value=reply):
                with self.assertRaises(marleyspoon.MarleySpoonError):
                    run(marleyspoon.get_menu("2026-W44", refresh=True))

    def test_an_unreachable_marley_spoon_says_so_in_our_words(self):
        with served(side_effect=httpx.ConnectError("secret detail")):
            with self.assertRaises(marleyspoon.MarleySpoonError) as caught:
                run(marleyspoon.get_menu("2026-W44"))
        self.assertNotIn("secret", str(caught.exception))

    def test_a_redirect_is_not_followed(self):
        with served(side_effect=[foreign("https://evil.example/graphql"), AssertionError("niet gevolgd")]) as ask:
            with self.assertRaises(marleyspoon.MarleySpoonError):
                run(marleyspoon.get_menu("2026-W44", refresh=True))
        self.assertEqual(ask.call_count, 1)

    def test_an_invalid_week_is_refused_before_any_request(self):
        with served(side_effect=AssertionError("geen verzoek")):
            for week in ("2026-W00", "2026-44", "../x"):
                with self.assertRaises(ValueError, msg=week):
                    run(marleyspoon.get_menu(week))

    def test_search_uses_only_the_menus_we_already_have(self):
        with served(return_value=answer([recipe(SLUG, "Bulgurbowl"), recipe(SLUG_B, "Butter chicken", subtitle="met rijst")])):
            run(marleyspoon.get_menu("2026-W44"))
        with served(side_effect=AssertionError("geen verzoek")):
            found = run(marleyspoon.search("BUTTER rijst"))
            self.assertEqual((found["total"], found["weeks"], found["recipes"][0]["week"]), (1, 1, "2026-W44"))
            self.assertEqual(run(marleyspoon.search("pizza"))["total"], 0)
            with self.assertRaises(ValueError):
                run(marleyspoon.search("  "))


class PauseTest(TempDataDirTest):
    def test_two_concurrent_requests_run_one_after_the_other_with_the_pause_between_them(self):
        events: list[str] = []
        waits: list[float] = []

        async def wait(seconds: float) -> None:
            waits.append(seconds)
            events.append("pauze")

        async def reply(request: httpx.Request) -> httpx.Response:
            events.append(f"start {request.url.path}")
            await asyncio.sleep(0)
            events.append(f"end {request.url.path}")
            return page()

        async def both() -> list[object]:
            return await asyncio.gather(
                marleyspoon._send("GET", "https://marleyspoon.nl/menu/a", marleyspoon.HOST),
                marleyspoon._send("GET", "https://marleyspoon.nl/menu/b", marleyspoon.HOST),
            )

        with (
            mock.patch.object(marleyspoon, "MIN_GAP", 0.5),
            mock.patch.object(marleyspoon, "_last_request", 0.0),
            mock.patch.object(marleyspoon, "_wait", wait),
            served(side_effect=reply),
        ):
            run(both())
        self.assertEqual(events, ["start /menu/a", "end /menu/a", "pauze", "start /menu/b", "end /menu/b"])
        self.assertEqual(len(waits), 1)
        self.assertGreater(waits[0], 0.4)
        self.assertLessEqual(waits[0], 0.5)


class RoutesTest(TempDataDirTest):
    def setUp(self):
        super().setUp()
        self.client = self.client_for(create_app())

    async def test_menu_and_search_routes(self):
        with served(return_value=answer([recipe(SLUG, "Bulgurbowl")])):
            body = (await self.client.get("/api/marleyspoon/menu?week=2026-W44")).get_json()
        self.assertEqual(body["recipes"][0]["key"], SLUG)
        self.assertEqual((await self.client.get("/api/marleyspoon/search?q=bulgur")).get_json()["total"], 1)
        self.assertEqual((await self.client.get("/api/marleyspoon/menu?week=nope")).status_code, 400)
        self.assertEqual((await self.client.get("/api/marleyspoon/search")).status_code, 400)

    async def test_a_menu_we_cannot_read_says_so_in_our_words(self):
        with served(return_value=answer([], status=503)):
            reply = await self.client.get("/api/marleyspoon/menu?week=2026-W44")
        self.assertEqual(reply.status_code, 424)
        self.assertIn("503", reply.get_json()["error"])

    async def test_import_sends_a_schema_org_recipe_to_mealie(self):
        with (
            mock.patch.object(mealie, "ensure_configured", new_callable=mock.AsyncMock),
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://mealie.example"),
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="home"),
            served(side_effect=detail_requests()),
            mock.patch.object(mealie, "import_via_jsonld", new_callable=mock.AsyncMock, return_value="bulgurbowl") as send,
        ):
            body = (await self.client.post(f"/api/marleyspoon/recipes/{SLUG}/import")).get_json()
        self.assertEqual(body, {"slug": "bulgurbowl", "mealieUrl": "https://mealie.example/g/home/r/bulgurbowl"})
        url, data = send.call_args.args
        self.assertEqual(url, f"https://marleyspoon.nl/menu/{SLUG}")
        self.assertEqual(data["recipeIngredient"], ["150g bulgur", "1 kleine bloemkool", "peper en zout"])

    async def test_import_without_mealie_says_so_and_asks_marley_spoon_nothing(self):
        with (
            mock.patch.object(mealie, "ensure_configured", new_callable=mock.AsyncMock, side_effect=RuntimeError("Mealie is niet gekoppeld.")),
            served(side_effect=AssertionError("niet ophalen")),
        ):
            reply = await self.client.post(f"/api/marleyspoon/recipes/{SLUG}/import")
        self.assertEqual((reply.status_code, reply.get_json()), (400, {"error": "Mealie is niet gekoppeld."}))

    async def test_an_invalid_key_is_refused_before_any_request(self):
        with mock.patch.object(mealie, "ensure_configured", new_callable=mock.AsyncMock), served(side_effect=AssertionError("geen verzoek")):
            reply = await self.client.post("/api/marleyspoon/recipes/zonder-id/import")
        self.assertEqual((reply.status_code, reply.get_json()), (400, {"error": "Geen geldig recept"}))

    async def test_a_refusal_is_retried_smaller_never_by_page_and_the_answer_of_mealie_stays_out(self):
        refused = mealie.MealieImportError("Mealie import mislukt (400): geheim", 400)
        with (
            mock.patch.object(mealie, "ensure_configured", new_callable=mock.AsyncMock),
            mock.patch.object(mealie, "recipe_page_url", new_callable=mock.AsyncMock, return_value="u"),
            served(side_effect=detail_requests() * 2),
            mock.patch.object(mealie, "import_via_jsonld", new_callable=mock.AsyncMock, side_effect=[refused, "slim"]) as send,
            mock.patch.object(mealie, "import_via_url", new_callable=mock.AsyncMock) as by_page,
        ):
            self.assertEqual((await self.client.post(f"/api/marleyspoon/recipes/{SLUG}/import")).get_json()["slug"], "slim")
            self.assertIn("image", send.call_args_list[0].args[1])
            self.assertNotIn("image", send.call_args_list[1].args[1])
            with mock.patch.object(mealie, "import_via_jsonld", new_callable=mock.AsyncMock, side_effect=refused):
                reply = await self.client.post(f"/api/marleyspoon/recipes/{SLUG}/import")
        by_page.assert_not_called()
        self.assertEqual((reply.status_code, reply.get_json()), (424, {"error": "Importeren in Mealie mislukt (Mealie antwoordde met status 400)"}))
        self.assertNotIn("geheim", reply.get_data(as_text=True))

    async def test_a_successful_and_a_failed_import_are_in_the_audit_log_without_the_token(self):
        with (
            mock.patch.object(mealie, "ensure_configured", new_callable=mock.AsyncMock),
            mock.patch.object(mealie, "recipe_page_url", new_callable=mock.AsyncMock, return_value="u"),
            served(side_effect=detail_requests() * 2),
            mock.patch.object(mealie, "import_via_jsonld", new_callable=mock.AsyncMock, side_effect=["pasta", KeyError("x")]),
        ):
            await self.client.post(f"/api/marleyspoon/recipes/{SLUG}/import")
            await self.client.post(f"/api/marleyspoon/recipes/{SLUG}/import")
        rows = (await audit.list_entries(service="marleyspoon", query="Mealie import"))["entries"]
        self.assertEqual(sorted(row["ok"] for row in rows), [False, True])
        self.assertEqual({row["url"] for row in rows}, {f"https://marleyspoon.nl/menu/{SLUG}"})
        self.assertNotIn(TOKEN, json.dumps([await audit.get_entry(row["id"]) for row in rows]))


if __name__ == "__main__":
    unittest.main()


async def test_a_redirect_to_another_host_is_named_as_such(data_dir, respx_mock) -> None:
    """Marley Spoon volgt geen redirects: een doorverwijzing naar een andere host krijgt haar eigen melding, een naar
    dezelfde host de gewone statusmelding."""
    respx_mock.route().mock(return_value=foreign("https://evil.example/graphql"))
    with mock.patch.object(marleyspoon, "MIN_GAP", 0), pytest.raises(marleyspoon.MarleySpoonError, match="ergens anders heen"):
        await marleyspoon._send("POST", f"https://{marleyspoon.API_HOST}/graphql", marleyspoon.API_HOST)
    respx_mock.route().mock(return_value=foreign(f"https://{marleyspoon.API_HOST}/elders"))
    with mock.patch.object(marleyspoon, "MIN_GAP", 0), pytest.raises(marleyspoon.MarleySpoonError, match="status 302"):
        await marleyspoon._send("POST", f"https://{marleyspoon.API_HOST}/graphql", marleyspoon.API_HOST)
    # De auditregel van een niet gevolgde doorverwijzing komt uit een eigen task; die moet klaar zijn voordat de loop en de
    # tijdelijke data-map verdwijnen (zie helpers.settle_audit).
    await settle_audit()
