"""De controlelijst zoekt een Engelse naam uit Mealie in het Nederlands (4.35.0).

De winkels zijn Nederlands: "bell pepper" gaf bij jumbo.com niets en "whipping cream" gaf clotted cream (23 december 2026). Mealie en
de schermen houden de Engelse naam; alleen de zoekopdracht naar de winkel is Nederlands.
"""

from unittest import mock

from test_cart_memory import MemoryCase, search_result

from mealieshopper import ah, cart_memory

PAPRIKA = search_result(1, "AH Rode paprika", "1 stuk", 0.99)
ORGANIC = search_result(2, "AH Biologisch Rode paprika", "1 stuk", 1.49)


class EnglishNamesTest(MemoryCase):
    async def preview(self, results, **body):
        """De regel uit de controlelijst, met de zoektermen die de winkel kreeg."""
        asked = []

        def search(query, limit=5):
            asked.append(query)
            return results.get(query, [])

        with mock.patch.object(ah, "search_products", side_effect=search):
            reply = await self.client.post("/api/ah/cart/preview", json=body)
        self.assertEqual(reply.status_code, 200)
        return reply.get_json()["items"][0], asked

    async def test_the_store_gets_the_dutch_name_and_the_list_keeps_the_english_one(self):
        """Bewaakt de kern: de winkel krijgt "paprika", de lijst toont nog steeds de naam uit Mealie."""
        row, asked = await self.preview({"paprika": [PAPRIKA]}, compare=True, items=[{"query": "bell pepper", "display": "2 bell peppers"}])
        self.assertEqual(asked, ["paprika"])
        self.assertEqual((row["query"], row["display"]), ("bell pepper", "2 bell peppers"))
        self.assertEqual(row["candidates"][0]["productId"], "1")

    async def test_the_english_name_is_the_fallback(self):
        """Bewaakt dat een vertaling waar de winkel niets voor heeft, geen product kost dat de Engelse naam wel vindt."""
        row, asked = await self.preview({"bell pepper": [PAPRIKA]}, compare=True, items=[{"query": "bell pepper"}])
        self.assertEqual(asked, ["paprika", "bell pepper"])
        self.assertEqual(row["candidates"][0]["productId"], "1")

    async def test_a_dutch_name_without_results_is_searched_once(self):
        """Bewaakt dat een Nederlandse naam geen tweede zoekopdracht kost."""
        row, asked = await self.preview({}, compare=True, items=[{"query": "paksoi"}])
        self.assertEqual((asked, row["candidates"]), (["paksoi"], []))

    async def test_a_name_that_is_also_normal_in_dutch_goes_to_the_store_unchanged(self):
        """Bewaakt de eis uit de review van #372: de winkel krijgt "bacon" en niet "spek", met één zoekopdracht."""
        for name in ("bacon", "lime", "noodles"):
            _, asked = await self.preview({}, compare=True, items=[{"query": name}])
            self.assertEqual(asked, [name])

    async def test_what_you_type_yourself_is_not_translated(self):
        """Bewaakt het zoekveld in de controlelijst: dat zoekt letterlijk wat je typt."""
        _, asked = await self.preview({}, items=[{"query": "bell pepper"}])
        self.assertEqual(asked, ["bell pepper"])

    async def test_prefer_organic_searches_in_dutch_too(self):
        """Bewaakt de extra zoekopdracht van Liever biologisch: geen mengsel als "biologisch bell pepper"."""
        results = {"paprika": [PAPRIKA], "biologisch paprika": [ORGANIC]}
        row, asked = await self.preview(results, compare=True, organic=True, items=[{"query": "bell pepper"}])
        self.assertEqual(asked, ["paprika", "biologisch paprika"])
        self.assertEqual(row["candidates"][0]["productId"], "2")

    async def test_an_earlier_choice_stays_with_the_english_name(self):
        """Bewaakt keuzes van voor 4.35.0: die staan onder de naam uit Mealie en moeten blijven werken."""
        await cart_memory.remember("owner", "ah", [{"query": "bell pepper", "productId": "3", "title": "AH Puntpaprika"}])
        results = {"paprika": [PAPRIKA], "AH Puntpaprika": [search_result(3, "AH Puntpaprika", "2 stuks", 1.99)]}
        row, _ = await self.preview(results, compare=True, items=[{"query": "bell pepper"}])
        self.assertEqual(row["candidates"][0]["productId"], "3")
        self.assertTrue(row["candidates"][0]["remembered"])
