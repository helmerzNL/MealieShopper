"""Regressietests voor de bugs die de eigenaar van de installatie meldde, een test per melding, met de melding erbij.

Elke melding hier is een keer gerepareerd en daarna weer stukgegaan, of had dat gekund zonder test. De tests lopen waar het
kan door de echte routes (`/api/offers`, `/api/prices/history`, `/healthz`) en door de echte scripts in Node, zodat een
nieuwe versie die het gedrag terugdraait hier rood wordt. Een nieuwe melding krijgt hier een nieuwe test.
"""

import gc
import gzip
import inspect
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import weakref
import zipfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

import httpx
import jsonschema
import jwt
import test_ah_orders  # als module: de opzet van het AH-mandje
import test_ah_price_index  # idem: de opzet van de ronde langs de prijsindex
import test_boot_js  # echte functies uit app.js in Node
import test_cook_step_links  # als module: een recept in Mealie en zijn opzet
import test_hardening_deploy  # idem: het startpunt van de container en de opzet met inloggen
import test_history_chart_js  # als module, voor de Node-opbouw van offers_history.js
import test_history_stores_js  # als module: anders draait pytest die tests hier nog een keer
import test_jumbo  # idem: de opzet van de Jumbo-login
import test_loose_names  # idem: de opzet van de losse aankoopnamen
import test_marleyspoon  # idem: de receptpagina van Marley Spoon
import test_offers  # idem: de opzet van de receptvoorstellen
import test_offers_scan_js  # idem: de Node-opbouw van offers.js
import test_offers_stores  # idem: de pagina's met producttegels van Picnic
import test_order_views  # idem: de Node-opbouw van order_views.js en de gedeelde keuzelijst
import test_picnic  # idem: de opzet van de Picnic-login
import test_price_archive
import test_price_import  # idem
import test_recipe_nutrition  # idem: de opzet van de receptencache
import test_recipe_view  # idem: de Node-opbouw van recipe_view.js
import test_shared_links  # idem: de gedeelde lijst en zijn opzet
import test_users  # idem: de passkey van een telefoon en de opzet met gebruikers
from helpers import SAFE_URL_JS, AppClient, AppTestCase, ReadResponse, db, returned, run, sent_json, served  # helpers zet ook het pad naar de app
from test_auth_password import PASSWORD, AuthPasswordTestCase
from test_prices import PricesCase, offer

from mealieshopper import (
    ah,
    ah_orders,
    ah_price_index,
    assets,
    auth,
    backup,
    deals,
    image_cache,
    jumbo,
    line_offers,
    loose_names,
    marleyspoon,
    offer_categories,
    offer_ranking,
    offers,
    offers_schedule,
    picnic,
    picnic_explore,
    price_archive,
    price_archive_tidy,
    price_import,
    prices,
    product_links,
)
from mealieshopper.app import create_app
from mealieshopper.forwarded import ForwardedHeaders

ROOT: Path = Path(__file__).resolve().parents[1]
TODAY: str = date.today().isoformat()


class TestHeapIsolationTest(unittest.TestCase):
    """2026-12-05: promotie-PR #358 faalt door GC van eerdere testapps tijdens een volgende aanvraag."""

    def test_finished_test_cycles_are_collected_without_disabling_gc(self):
        from conftest import collect_finished_test_cycles

        class Cycle:
            def __init__(self):
                self.self_reference = self

        enabled = gc.isenabled()
        gc.disable()
        try:
            previous = Cycle()
            previous_ref = weakref.ref(previous)
            current = Cycle()
            current_ref = weakref.ref(current)
            del previous
            self.assertIsNotNone(previous_ref())
            if enabled:
                gc.enable()
            collect_finished_test_cycles.__wrapped__()
            self.assertIsNone(previous_ref())
            self.assertIs(current_ref(), current)
            self.assertEqual(gc.isenabled(), enabled)
        finally:
            if enabled:
                gc.enable()
            else:
                gc.disable()


@unittest.skipUnless(shutil.which("node"), "Node is niet geinstalleerd")
class OidcLoginButtonTest(unittest.TestCase):
    """2026-12-05: eigen OIDC-knopnaam en duidelijke afstand onder Inloggen/Passkey."""

    def test_2026_12_05_oidc_block_preserves_names_and_local_login(self):
        script = r"""
const nodes = {};
const $ = selector => nodes[selector] ||= {hidden: false, textContent: "", disabled: false};
const state = {auth: {enabled: true, methods: {password: true, passkey: true, oidc: true}, oidc: {providerName: ""}}};
let language = "nl";
const dictionaries = {};
const I18N = {add: (lang, values) => dictionaries[lang] = values};
const t = (key, vars = {}) => (dictionaries[language][key] || key).replace(/\{(\w+)\}/g, (_, name) => vars[name] ?? "");
function webauthnUnavailableReason() { return ""; }
function syncAppInert() {}
"""
        for language in ("nl", "en"):
            path = json.dumps(str(ROOT / "static" / "i18n" / f"{language}.js"))
            script += f"eval(require('fs').readFileSync({path}, 'utf8'));\n"
        script += test_boot_js.function_source(test_boot_js.APP_JS, "renderAuthState")
        script += """
const results = [];
for (language of ["nl", "en"]) {
  for (const providerName of ["Authentik", "<img src=x onerror=alert(1)>", ""]) {
    state.auth.oidc.providerName = providerName;
    renderAuthState();
    results.push($("#login-oidc").textContent);
  }
}
state.auth.methods.oidc = false;
renderAuthState();
results.push([$("#login-oidc-box").hidden, $("#login-form").hidden, $("#login-passkey-box").hidden]);
state.auth.methods.oidc = true;
state.loginTicket = "mfa-ticket";
renderAuthState();
results.push([$("#login-oidc-box").hidden, $("#login-form").hidden, $("#login-passkey-box").hidden, $("#mfa-form").hidden]);
state.loginTicket = "";
state.auth.methods.passkey = false;
renderAuthState();
results.push([$("#login-oidc-box").hidden, $("#login-form").hidden, $("#login-passkey-box").hidden, $("#login-or").hidden]);
state.auth.methods.password = false;
renderAuthState();
results.push([$("#login-oidc-box").hidden, $("#login-or").hidden]);
console.log(JSON.stringify(results));
"""
        results = test_boot_js.run_node(self, script)
        self.assertEqual(
            results,
            [
                "Inloggen via Authentik",
                "Inloggen via <img src=x onerror=alert(1)>",
                "Inloggen via OIDC",
                "Sign in with Authentik",
                "Sign in with <img src=x onerror=alert(1)>",
                "Sign in with OIDC",
                [True, False, False],
                [True, True, True, False],
                [False, False, True, True],
                [False, True],
            ],
        )
        template = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertRegex(
            template,
            r'<div class="auth-form" id="login-oidc-box" hidden>\s*'
            r'<a class="button button--secondary" id="login-oidc" href="/api/auth/oidc/start">OIDC</a>\s*</div>',
        )
        self.assertLess(template.index('id="login-passkey-box"'), template.index('id="login-oidc-box"'))


def days(n: int) -> str:
    return (date.today() + timedelta(days=n)).isoformat()


def order_item(product_id: int, title: str, price: float, unit_size: str = "500 g") -> dict:
    return {
        "productId": product_id,
        "title": title,
        "brand": "AH",
        "unitSize": unit_size,
        "quantity": 1,
        "amount": price,
        "price": price,
        "priceBeforeBonus": None,
        "bonus": False,
        "taxonomy": "",
        "image": "https://static.ah.nl/x.png",
    }


class PriceHistoryLinkTest(PricesCase):
    """Meldingen over het doorklikken naar de prijsgeschiedenis: het product uit de link hoort er altijd in, bovenaan."""

    async def linked(self, query: str, pin: str, **params: str) -> list[dict]:
        client = self.client_for(create_app())
        response = await client.get(
            "/api/prices/history",
            query_string={
                "store": "ah",
                "q": query,
                "limit": "30",
                "pin": pin,
                **params,
            },
        )
        self.assertEqual(response.status_code, 200)
        return response.get_json()["products"]

    async def test_2026_11_08_offer_card_of_next_week_finds_the_product_by_id(self):
        # "als ik van /offers doorklik naar het eerste product dan zie ik geen resultaten. daarnaast lijkt hij weer te zoeken op
        # basis van product naam in plaats van product id" (4.1.4). De bonus van volgende week staat nog niet in offer_history.
        await self.sync_offer(
            f"{TODAY}T05:00:00+00:00",
            offer(
                "233387",
                "Dr. Oetker Casa di mama pizza salame extra piccante",
                3.65,
                4.29,
                "Bonus Box 15% korting",
                validFrom=days(7),
                validUntil=days(13),
            ),
        )
        await prices.record(
            "ah",
            [
                {
                    "id": "514010",
                    "title": "Dr. Oetker Casa di mama pizza salami",
                    "price": 4.29,
                }
            ],
        )
        found = await self.linked("Dr. Oetker Casa di mama", "233387")
        self.assertEqual(found[0]["productId"], "233387")
        self.assertEqual(found[0]["upcoming"]["validFrom"], days(7))
        self.assertIn(
            "514010",
            [p["productId"] for p in found],
            "de andere producten met die naam staan eronder",
        )
        # Ook als de naam in de link anders is dan in de geschiedenis, en met "Alleen eerder gekocht" aan.
        self.assertEqual(
            (await self.linked("een heel andere naam", "233387", bought="1"))[0]["productId"],
            "233387",
        )

    async def test_2026_11_09_product_from_an_open_order_is_found_by_id(self):
        # "als ik nu vanaf hier doorklik naar de prijsgeschiedenis gaat het weer niet per id en zie ik weer geen resultaten"
        # (4.1.7): AH Sweet Palermo rode puntpaprika stond alleen in een bestelling die nog open was.
        await self.ah_order(
            913252041,
            "open",
            days(-6),
            order_item(579310, "AH Sweet Palermo rode puntpaprika", 3.49),
        )
        await prices.record(
            "ah",
            [
                {
                    "id": "folder-like",
                    "title": "AH Sweet Palermo rode puntpaprika zak 500 gram",
                    "price": 2.49,
                }
            ],
        )
        found = await self.linked("AH Sweet Palermo rode puntpaprika", "579310")
        self.assertEqual(
            (found[0]["productId"], found[0]["title"], found[0]["unitSize"]),
            ("579310", "AH Sweet Palermo rode puntpaprika", "500 g"),
        )

    async def test_2026_11_09_product_from_a_receipt_link_is_found_by_id(self):
        # Een bonregel met een artikelnummer dat AH aan een webwinkelproduct koppelde, zonder aankoop die de catalogus telt.
        with closing(db(ah_orders)) as conn, conn:
            conn.execute(
                "INSERT INTO ah_receipt_products (receipt_product_id, product_id, title, checked_at, image) VALUES (22924, 100845, "
                "'AH Gekoelde sinaasappeldrank', '2026-11-06T09:42:43+00:00', '')"
            )
        self.assertEqual(
            (await self.linked("AH Gekoelde sinaasappeldrank", "100845"))[0]["productId"],
            "100845",
        )

    async def test_2026_11_09_offer_that_started_before_the_nightly_sync_is_found(self):
        # Om middernacht begint de nieuwe bonusweek; offer_history krijgt de aanbieding pas bij de synchronisatie van die nacht.
        await self.sync_offer(
            f"{TODAY}T05:00:00+00:00",
            offer(
                "188141",
                "AH Geschilde bospeen",
                1.29,
                1.79,
                "25% korting",
                validFrom=days(1),
                validUntil=days(7),
            ),
        )
        found = (await prices.history("ah", "bospeen", 30, today=days(1), pin="188141"))["products"]
        self.assertEqual(found[0]["productId"], "188141")  # hoe hij dan telt: zie de test hieronder

    async def test_2026_11_09_offer_that_started_at_midnight_counts_and_has_a_chart(self):
        # "werkt nogsteeds niet zo te zien. ik zie hier staan 0 keer in de aanbieding en ik zie geen prijs grafiek" (4.1.8): de
        # bonusweek begon om middernacht, offer_history krijgt hem pas bij de synchronisatie van die nacht.
        await self.sync_offer(
            f"{TODAY}T05:00:00+00:00",
            offer(
                "233387",
                "Dr. Oetker Casa di mama pizza salame extra piccante",
                3.65,
                4.29,
                "Bonus Box 15% korting",
                validFrom=days(1),
                validUntil=days(7),
            ),
        )

        class Tomorrow(date):
            @classmethod
            def today(cls):
                return date.today() + timedelta(days=1)

        with mock.patch.object(offers, "date", Tomorrow):
            product = (await prices.history("ah", "Dr. Oetker", 30, today=days(1), pin="233387"))["products"][0]
        self.assertEqual((product["productId"], product["timesOnOffer"], product["onOfferNow"], product["upcoming"]), ("233387", 1, True, None))
        self.assertEqual([(e["start"], e["price"], e["priceBefore"]) for e in product["episodes"]], [(days(1), 3.65, 4.29)])
        self.assertEqual(product["regularPrice"], 4.29, "de prijs ervoor geeft de grafiek een gewone prijs")

    async def test_2026_11_09_the_folder_offers_for_the_whole_line_are_in_the_history(self):
        # "maar dan nog klopt het niet, die dr. oetker pizza's zijn zeer regelmatig in de aanbieding, waar is de geschiedenis?"
        # (4.1.9). Het folderarchief noemt ze als actie voor de hele lijn ("Alle Dr. Oetker Casa di Mama pizza's"): de import gooide
        # die als combi weg, en een folderproduct "Dr. Oetker Casa di Mama" hoorde bij geen enkele pizza.
        await self.sync_offer(
            f"{TODAY}T05:00:00+00:00",
            offer(
                "233387",
                "Dr. Oetker Casa di mama pizza salame extra piccante",
                3.65,
                4.29,
                "Bonus Box 15% korting",
                validFrom=TODAY,
                validUntil=days(6),
            ),
        )
        folder = [
            ("folder:a", "Folder: Alle Dr. Oetker Casa di Mama pizza's", "2009-10-26", "2009-11-01", "2 dozen, actie 3.50, was 2 stuks 5.38"),
            ("folder:b", "Folder: Dr. Oetker Casa di Mama", "2016-11-14", "2016-11-20", "2 voor 4.00"),
            ("folder:c", "Folder: Dr. Oetker pizza's", "2016-11-14", "2016-11-20", "dezelfde week: telt een keer"),
            ("folder:d", "Folder: Alle Dr. Oetker Ristorante pizza's", "2017-01-09", "2017-01-15", "een andere lijn"),
            ("folder:e", "Folder: Dr. Oetker Casa di Mama", TODAY, days(6), "de week van de eigen aanbieding"),
        ]
        with closing(db(prices)) as conn, conn:
            for product_id, title, start, end, label in folder:
                conn.execute(
                    "INSERT INTO offer_history (store, product_id, title, brand, promo_label, valid_from, valid_until, first_seen, last_seen, "
                    "ended_at) VALUES ('ah', ?, ?, 'Folderarchief', ?, ?, ?, ?, ?, ?)",
                    (product_id, title, label, start, end, f"{start}T00:00:00+00:00", f"{end}T23:59:59+00:00", f"{end}T23:59:59+00:00"),
                )
        product = (await self.linked("Dr. Oetker Casa di mama pizza salame extra piccante", "233387"))[0]
        self.assertEqual(product["productId"], "233387")
        self.assertEqual(
            [(line["start"], line["title"], line["promoLabel"]) for line in product["lineOffers"]],
            [
                ("2009-10-26", "Folder: Alle Dr. Oetker Casa di Mama pizza's", "2 dozen, actie 3.50, was 2 stuks 5.38"),
                ("2016-11-14", "Folder: Dr. Oetker Casa di Mama", "2 voor 4.00"),
            ],
        )
        self.assertEqual((product["timesInLineOffer"], product["timesOnOffer"]), (2, 1))

    async def test_2026_11_09_line_offers_have_a_price_per_piece_and_purchases_give_the_regular_price(self):
        # "ik zie nogsteeds geen andere prijzen behalve de huidige hier ... ik weet zeker dat ik deze ook meermaals besteld heb dus
        # ook dat mist hierbij. de prijsgrafiek is ook stuk nu." (4.1.10, Dr. Oetker Casa di mama pizza salami, 514010). Het archief
        # gaf "2 voor 6.00" de ene week als 3.00 per stuk en de andere als 6.00 voor twee, de import gooide de prijs zonder
        # verpakking weg, en de gewone prijs kwam alleen uit de bestelling van de laatste tien dagen.
        await self.sync_offer(
            f"{TODAY}T05:00:00+00:00",
            offer(
                "514010",
                "Dr. Oetker Casa di mama pizza salami",
                3.65,
                4.29,
                "Bonus Box 15% korting",
                unitSize="390 g",
                validFrom=TODAY,
                validUntil=days(6),
            ),
        )
        folder = [
            ("folder:a", "Folder: Alle Dr. Oetker Casa di Mama en Tradizionale", "2024-07-01", 3.0, 4.29, "2 voor: 6.00, was 8.58"),
            ("folder:a", "Folder: Alle Dr. Oetker Casa di Mama en Tradizionale", "2024-09-30", 6.0, 8.58, "Diepvries2 voor: 6.00, was 2 stuks 8.58"),
            ("folder:b", "Folder: Alle Dr. Oetker Casa di Mama", "2026-08-31", None, None, "1+1 kosteloos Diepvries, actie 1+1 gratis"),
            ("folder:c", "Folder: Diverse Dr. Oetker", "2026-09-07", 1.78, 2.09, "15 procent voordeel Bijv. brownies choco, actie 1.78, was 2.09"),
        ]
        with closing(db(prices)) as conn, conn:
            for product_id, title, start, price, before, label in folder:
                end = (date.fromisoformat(start) + timedelta(days=6)).isoformat()
                conn.execute(
                    "INSERT INTO offer_history (store, product_id, title, brand, price, price_before, promo_label, valid_from, valid_until, "
                    "first_seen, last_seen, ended_at) VALUES ('ah', ?, ?, 'Folderarchief', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        product_id,
                        title,
                        price,
                        before,
                        label,
                        start,
                        end,
                        f"{start}T00:00:00+00:00",
                        f"{end}T23:59:59+00:00",
                        f"{end}T23:59:59+00:00",
                    ),
                )
        with closing(db(price_import)) as conn, conn:
            conn.execute(
                "INSERT INTO imported_purchases (store, order_ref, position, day, title, quantity, paid, regular, imported_at) "
                "VALUES ('ah', '232668613', 1, '2024-07-04', 'Dr. Oetker Casa di mama pizza salami', 1, 3.0, 4.29, ?)",
                (f"{TODAY}T00:00:00+00:00",),
            )
        product = (await self.linked("Dr. Oetker Casa di mama pizza salami", "514010"))[0]
        self.assertEqual(product["productId"], "514010")
        self.assertEqual(
            [(line["start"], line["price"], line["priceBefore"]) for line in product["lineOffers"]],
            [("2024-07-01", 3.0, 4.29), ("2024-09-30", 3.0, 4.29), ("2026-08-31", 2.15, 4.29)],
            "per stuk, zonder de brownies",
        )
        self.assertEqual([(purchase["date"], purchase["price"]) for purchase in product["purchases"]], [("2024-07-04", 3.0)])
        self.assertEqual(product["regular"][0]["from"], "2024-07-04", "de gewone prijs uit de ingelezen aankoop")
        self.assertEqual(product["unitSize"], "390 g")

    def test_2026_11_09_line_offers_from_the_archive_are_kept_on_import(self):
        # Dezelfde melding: met "Ook regels bewaren die bij geen product van jou horen" blijft een combi als eigen folderproduct.
        line = {
            "store": "ah",
            "product_id": "folder:x",
            "title": "Folder: Alle Dr. Oetker Casa di Mama pizza's",
            "price": None,
            "price_before": None,
            "unit_size": None,
            "description": "2 dozen",
            "source_title": "Alle Dr. Oetker Casa di Mama pizza's",
            "promo_label": "Folder | 2 dozen | bron: oud=2 stuks 5.38, actie=3.50 | prijs onzeker",
            "url": "https://www.supermarktaanbiedingen.com/folders/albert_heijn/2009/44/x",
        }
        with closing(db(prices)) as conn:
            kept = price_archive_tidy.Tidy(conn, keep_unlinked=True).offer(dict(line))
            dropped = price_archive_tidy.Tidy(conn).offer(dict(line))
        self.assertEqual((kept["product_id"], kept["promo_label"]), ("folder:x", "2 dozen, actie 3.50, was 2 stuks 5.38"))
        self.assertIsNone(dropped, "zonder keep_unlinked komt een combi er nog steeds niet in")

    async def test_an_unknown_id_changes_nothing(self):
        await prices.record("ah", [{"id": "1", "title": "AH Pindakaas", "price": 2.99}])
        self.assertEqual([p["productId"] for p in await self.linked("pindakaas", "99999999")], ["1"])


class SameNameTwoProductsTest(PricesCase):
    """2026-11-10: "ik zie hier 3x hetzelfde product, waarom zijn die niet samengevoegd?" (AH Sweet Palermo rode puntpaprika).

    AH verkoopt twee artikelen met op een hoofdletter na dezelfde naam: 2 stuks (123865, bekend van de kassabon) en een zak van
    500 gram (579310, bekend van een bestelling die nog open staat). De ingelezen aankopen hebben alleen die naam en bleven als
    derde rij `import:<naam>` staan.
    """

    NAME: str = "AH Sweet Palermo rode puntpaprika"
    IMPORTED: tuple[tuple[str, str, str, float, float], ...] = (
        ("M1", "2021-04-28", "AH Sweet palermo rode puntpaprika", 1.19, 1.55),
        ("M2", "2026-07-24", "AH Sweet palermo rode puntpaprika", 2.29, 3.29),
        ("M3", "2026-07-28", "AH Sweet palermo rode puntpaprika", 0.99, 1.69),
        ("M4", "2026-09-05", "AH Sweet Palermo rode puntpaprika", 2.23, 3.19),
    )

    async def asyncSetUp(self) -> None:
        self.ah_receipt("R1", "2024-11-11T12:00:00", (526638, "PUNTPAPRIKA", 1, 1.59, 1.59))
        self.ah_receipt("R2", "2025-06-06T12:00:00", (526638, "PUNTPAPRIKA", 1, 1.69, 1.69))
        with closing(db(ah_orders)) as conn, conn:
            conn.execute(
                "INSERT INTO ah_receipt_products (receipt_product_id, product_id, title, checked_at) "
                "VALUES (526638, 123865, 'AH Sweet palermo rode puntpaprika', 'x')"
            )
        await self.ah_order(913252041, "open", days(-7), order_item(579310, self.NAME, 3.49))
        with closing(db(price_import)) as conn, conn:
            conn.executemany(
                "INSERT INTO imported_purchases (store, order_ref, position, day, title, quantity, paid, regular, imported_at) "
                "VALUES ('ah', ?, 1, ?, ?, 1, ?, ?, 'x')",
                self.IMPORTED,
            )

    async def bought(self) -> dict[str, list[str]]:
        products: list[dict] = (await prices.history("ah", self.NAME, 50, today=TODAY))["products"]
        return {product["productId"]: [purchase["date"] for purchase in product["purchases"]] for product in products}

    async def test_imported_purchases_join_the_product_with_the_nearest_price(self) -> None:
        self.assertEqual(
            await self.bought(),
            {"579310": ["2026-07-24", "2026-09-05"], "123865": ["2021-04-28", "2024-11-11", "2025-06-06", "2026-07-28"]},
            "geen derde rij import:<naam>: de prijs kiest tussen de twee artikelen",
        )

    async def test_one_product_with_the_name_gets_every_imported_purchase(self) -> None:
        # Zonder de bonkoppeling kent de app alleen de zak van 500 gram: dan is er niets te kiezen.
        with closing(db(ah_orders)) as conn, conn:
            conn.execute("DELETE FROM ah_receipt_products")
        found: dict[str, list[str]] = await self.bought()
        self.assertEqual(found["579310"], ["2021-04-28", "2026-07-24", "2026-07-28", "2026-09-05"])
        self.assertNotIn("import:ah sweet palermo rode puntpaprika", found)

    def test_a_price_that_does_not_clearly_choose_keeps_the_first_product(self) -> None:
        # Uit de productiedata: een krat naast twee flesjes zegt niets, en 6,03 naast 6,46 is geen keuze.
        bottles: dict[str, tuple[float, ...]] = {"230582": (1.47,), "364160": (1.64, 1.67)}
        self.assertIsNone(prices._nearest_priced(bottles, {"regular": 7.49, "paid": 7.49}, "230582"))
        close: dict[str, tuple[float, ...]] = {"232208": (6.0, 6.03), "4044": (4.26, 6.46, 17.29)}
        self.assertIsNone(prices._nearest_priced(close, {"regular": 7.12, "paid": None}, "232208"))
        self.assertIsNone(prices._nearest_priced(close, {"regular": None, "paid": None}, "232208"), "zonder prijs valt er niets te kiezen")
        pack: dict[str, tuple[float, ...]] = {"238770": (7.99,), "606448": (2.49,)}
        self.assertEqual(prices._nearest_priced(pack, {"regular": 1.79, "paid": None}, "238770"), "606448")
        unpriced: dict[str, tuple[float, ...]] = {"231530": (), "395946": (2.29, 2.49)}
        self.assertEqual(prices._nearest_priced(unpriced, {"regular": 3.09, "paid": None}, "231530"), "395946")

    async def test_the_orders_page_links_the_name_to_a_known_product(self) -> None:
        linked: dict[str, dict] = await prices.link_names("ah", [self.NAME])
        self.assertIn(linked[self.NAME]["productId"], {"579310", "123865"})


class ReceiptLinkedPackSizeTest(PricesCase):
    """2026-11-10: "bij dit product staat niet hoeveel het is. is het X gram, X aantal?" (123865, AH Sweet palermo rode
    puntpaprika). De app kende het product alleen van de kassabon, en de bonkoppeling bewaarde de naam en de foto, niet de inhoud."""

    def link(self, **columns: str | None) -> None:
        self.ah_receipt("R1", "2025-06-06T12:00:00", (526638, "PUNTPAPRIKA", 1, 1.69, 1.69))
        row: dict[str, str | int | None] = {
            "receipt_product_id": 526638,
            "product_id": 123865,
            "title": "AH Sweet palermo rode puntpaprika",
            "checked_at": "x",
            "image": "https://static.ah.nl/p.png",
            **columns,
        }
        with closing(db(ah_orders)) as conn, conn:
            conn.execute(f"INSERT INTO ah_receipt_products ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))

    async def test_the_price_history_shows_the_pack_size_of_the_link(self) -> None:
        self.link(brand="AH", unit_size="2 stuks")
        product: dict = await self.product("123865")
        self.assertEqual((product["unitSize"], product["brand"]), ("2 stuks", "AH"))

    async def test_a_size_in_the_search_finds_the_product(self) -> None:
        self.link(brand="AH", unit_size="2 stuks")
        found: list[str] = [p["productId"] for p in (await self.history(query="puntpaprika 2 stuks"))["products"]]
        missed: list[str] = [p["productId"] for p in (await self.history(query="puntpaprika 500 gram"))["products"]]
        self.assertEqual((found, missed), (["123865"], []))

    async def test_an_imported_purchase_of_the_product_shows_the_pack_size_too(self) -> None:
        self.link(brand="AH", unit_size="2 stuks")
        with closing(db(price_import)) as conn, conn:
            conn.execute(
                "INSERT INTO imported_purchases (store, order_ref, position, day, title, quantity, paid, regular, imported_at) "
                "VALUES ('ah', 'M1', 1, '2025-07-28', 'AH Sweet palermo rode puntpaprika', 1, 0.99, 1.69, 'x')"
            )
        linked: dict[str, dict] = await prices.link_names("ah", ["AH Sweet palermo rode puntpaprika"])
        self.assertEqual(linked["AH Sweet palermo rode puntpaprika"]["unitSize"], "2 stuks", "de bestelpagina")
        product: dict = await self.product("123865")
        self.assertEqual(product["unitSize"], "2 stuks", "de nieuwste gewone prijs komt uit de ingelezen aankoop")
        self.assertEqual(product["regularPerUnit"], prices.unit_price(1.69, "2 stuks"), "en dus ook de prijs per stuk")

    async def test_an_old_link_with_a_photo_still_gets_its_pack_size(self) -> None:
        self.link()  # van voor deze fix: wel een foto, geen inhoud
        answer: list[dict] = [
            {
                "id": 123865,
                "title": "AH Sweet palermo rode puntpaprika",
                "brand": "AH",
                "unitSize": "2 stuks",
                "image": "https://static.ah.nl/new.png",
            }
        ]
        with mock.patch.object(ah, "get_products_by_ids", new_callable=mock.AsyncMock, return_value=answer) as lookup:
            first: dict | None = await ah_orders.backfill_receipt_images_nightly("2026-11-10T03:00:00+00:00")
            second: dict | None = await ah_orders.backfill_receipt_images_nightly("2026-11-11T03:00:00+00:00")
        self.assertEqual(
            (lookup.call_count, first, second), (1, {"products": 0, "requests": 1, "failed": 0}, None), "een keer, daarna is het compleet"
        )
        with closing(db(ah_orders)) as conn:
            saved: tuple = tuple(conn.execute("SELECT brand, unit_size, image FROM ah_receipt_products WHERE product_id = 123865").fetchone())
        self.assertEqual(saved, ("AH", "2 stuks", "https://static.ah.nl/p.png"), "de foto die er al was blijft")
        self.assertEqual((await self.product("123865"))["unitSize"], "2 stuks")

    async def test_a_link_to_another_product_forgets_the_old_pack_size(self) -> None:
        self.link(brand="AH", unit_size="2 stuks")
        with closing(db(ah_orders)) as conn, conn:
            conn.execute(ah_orders._UPSERT_RECEIPT_PRODUCT, (526638, 579310, "AH Sweet Palermo rode puntpaprika", "y", "https://static.ah.nl/q.png"))
            conn.execute(ah_orders._UPSERT_RECEIPT_PRODUCT, (526638, 579310, "AH Sweet Palermo rode puntpaprika", "z", "https://static.ah.nl/q.png"))
            saved: tuple = tuple(conn.execute("SELECT product_id, brand, unit_size FROM ah_receipt_products").fetchone())
        self.assertEqual(saved, (579310, None, None))


class OrdersSyncedNightlyTest(PricesCase):
    """2026-11-10: bij dezelfde melding stond de bestelling van 3 november een week na de bezorging nog op "open", en haar
    producten ontbraken in de prijsgeschiedenis. Bestellingen en kassabonnen kwamen alleen binnen via de knop op de bestelpagina."""

    async def run_daily(self, **kwargs: bool) -> dict:
        with (
            mock.patch.object(offers, "sync_all", new_callable=mock.AsyncMock, return_value={"stores": {}}),
            mock.patch.object(ah_orders, "resolve_receipt_products_nightly", new_callable=mock.AsyncMock, return_value=None),
            mock.patch.object(ah_orders, "backfill_receipt_images_nightly", new_callable=mock.AsyncMock, return_value=None),
            mock.patch.object(image_cache, "prefetch_nightly", new_callable=mock.AsyncMock, return_value=None),
            mock.patch.object(image_cache, "prefetch_async", new_callable=mock.AsyncMock, return_value=None),
        ):
            return await offers_schedule.run_all("scheduled", **kwargs)

    async def test_the_daily_run_marks_a_delivered_order_as_delivered(self) -> None:
        await auth.set_secret("AH_REFRESH_TOKEN", "token")
        item: dict = order_item(579310, "AH Sweet Palermo rode puntpaprika", 3.49)
        await self.ah_order(913252041, "open", days(-7), item)
        delivered: dict = {"id": 913252041, "deliveryDate": days(-7), "deliveryStatus": "DELIVERED"}
        with (
            mock.patch.object(ah, "get_open_fulfillments", new_callable=mock.AsyncMock, return_value=[]),
            mock.patch.object(ah_orders, "_closed_orders", new_callable=mock.AsyncMock, return_value=[delivered]),
            mock.patch.object(ah_orders, "_details_or_none", new_callable=mock.AsyncMock, return_value={"items": [item]}),
            mock.patch.object(ah_orders, "sync_receipts", new_callable=mock.AsyncMock, return_value={"new": 0}),
        ):
            result: dict = await self.run_daily()
        self.assertNotIn("error", result["purchases"]["ah"]["orders"])
        self.assertEqual(result["purchases"]["ah"]["receipts"], {"new": 0})
        bought: dict[str, list[str]] = {
            product["productId"]: [purchase["date"] for purchase in product["purchases"]]
            for product in (await prices.history("ah", "", 50, today=TODAY))["products"]
        }
        self.assertEqual(bought, {"579310": [days(-7)]}, "geleverd, dus een aankoop")

    async def test_the_button_does_not_wait_for_the_stores(self) -> None:
        await auth.set_secret("AH_REFRESH_TOKEN", "token")
        with mock.patch.object(ah_orders, "sync_orders", new_callable=mock.AsyncMock) as orders:
            result: dict = await self.run_daily(wait_for_images=False)
        self.assertEqual((orders.call_count, "purchases" in result), (0, False))


class BestOffersTest(PricesCase):
    """Meldingen over de volgorde van de aanbiedingen: de beste bovenaan."""

    async def test_2026_11_09_the_best_offer_is_the_lowest_price_of_the_year(self):
        # "daarnaast wil ik de beste aanbiedingen bovenaan, waarbij beste de laagste prijs van het afgelopen jaar is" (4.2.0). De
        # laagste prijs komt uit alles wat de app bewaart, ook het folderarchief, niet alleen uit wat de app zelf een jaar lang mat.
        with closing(db(prices)) as conn, conn:
            for start in (-370, -200):  # een folderweek van ruim een jaar terug geeft de dekking, een van dit jaar de laagste prijs
                conn.execute(
                    "INSERT INTO offer_history (store, product_id, title, brand, price, price_before, promo_label, valid_from, valid_until, first_seen, last_seen, ended_at) "
                    "VALUES ('ah', 'folder:a', 'Folder: Alle Dr. Oetker Casa di Mama', 'Folderarchief', 2.15, 4.29, '1+1 gratis', ?, ?, ?, ?, ?)",
                    (
                        days(start),
                        days(start + 6),
                        f"{days(start)}T00:00:00+00:00",
                        f"{days(start + 6)}T23:59:59+00:00",
                        f"{days(start + 6)}T23:59:59+00:00",
                    ),
                )
        await self.sync_offer(
            f"{TODAY}T05:00:00+00:00",
            offer(
                "514010",
                "Dr. Oetker Casa di mama pizza salami",
                2.15,
                4.29,
                "nu 2,15",
                unitSize="390 g",
                brand="Dr. Oetker",
                validFrom=TODAY,
                validUntil=days(6),
            ),
            offer(
                "233387",
                "Dr. Oetker Casa di mama pizza salame extra piccante",
                3.65,
                4.29,
                "nu 3,65",
                unitSize="415 g",
                brand="Dr. Oetker",
                validFrom=TODAY,
                validUntil=days(6),
            ),
        )
        client = self.client_for(create_app())
        response = await client.get("/api/offers?store=ah")
        self.assertEqual(response.status_code, 200)
        by_id = {item["id"]: item for item in response.get_json()["offers"]}
        self.assertEqual((by_id["514010"]["yearLow"]["status"], by_id["514010"]["yearLow"]["price"]), ("lowest", 2.15))
        self.assertEqual((by_id["233387"]["yearLow"]["status"], by_id["233387"]["yearLow"]["above"]), ("above", 1.5))


class JsonBodyTest(AppTestCase):
    """Melding van 2026-11-07: `/api/backup/jobs` en `/api/price-archive/jobs` gaven een 500 op een JSON-body die geen object is.
    Elke POST-route die een JSON-body leest, krijgt hier `"x"` en geeft dan een 400 (request_body.json_object), of de status uit
    de uitzonderingslijst voor routes die de body anders lezen. Een nieuwe route zonder vermelding laat de test falen."""

    # Routes die de body niet als JSON-object lezen, met de status die ze op `"x"` geven: de uploadroutes controleren eerst het
    # token in het pad (404 voor een onbekend token), de OAuth-routes van de MCP-server lezen een formulier of JSON (404 zolang
    # OAuth niet is ingesteld, en `/oauth/revoke` geeft altijd 200, zoals RFC 7009 vraagt).
    BODY_EXEMPT: dict[str, int] = {
        "/api/backup/uploads/<token>": 404,
        "/api/backup/uploads/<token>/stage": 404,
        "/api/price-archive/uploads/<token>": 404,
        "/api/price-archive/uploads/<token>/stage": 404,
        "/api/auth/logout": 200,  # leest alleen de cookie (om de sessie in te trekken), geen body
        "/api/auth/oidc/link": 403,  # vereist eerst een echte gebruikerssessie en de OIDC-actieheader
        "/api/server-settings/oidc": 403,  # blijft eigenaar-only, ook als algemene authenticatie uit staat
        "/api/price-archive/export": 200,  # leest alleen queryparameters
        "/api/picnic/explore": 200,  # leest alleen queryparameters
        "/mcp": 404,  # JSON-RPC, en zonder OAuth-instelling niet beschikbaar
        "/oauth/authorize": 404,
        "/oauth/register": 404,
        "/oauth/token": 404,
        "/oauth/revoke": 200,
    }
    # Routes die de body niet lezen maar wel naar buiten gaan (de AH-loginproxy stuurt alles door, het prijsarchief haalt een site op):
    # in de tests stopt de netwerkwacht die met een fout, dus die slaan we over.
    BODY_SKIPPED: set[str] = {"/api/ah/auth/proxy", "/api/ah/auth/proxy/<path:proxy_path>", "/api/price-archive/fetch"}

    async def test_2026_11_07_a_non_object_json_body_never_gives_a_500(self):
        # Zonder inloggen (zoals een installatie zonder wachtwoord of passkey), anders stopt elke route al op een 401.
        patcher = mock.patch.dict(os.environ, {"PASSKEY_AUTH_ENABLED": "false"})
        patcher.start()
        self.addCleanup(patcher.stop)
        app = create_app()
        client = self.client_for(app)
        wrong: list[str] = []
        for rule in sorted(app.url_map.iter_rules(), key=lambda r: r.rule):
            methods = (rule.methods or set()) & {"POST", "PUT", "PATCH"}
            if not methods or rule.endpoint == "static" or rule.rule in self.BODY_SKIPPED:
                continue
            source = inspect.getsource(app.view_functions[rule.endpoint])
            if not re.search(r"get_json|json_object|form_or_json|get_data|request\.", source) and "body" not in source:
                continue  # leest de aanvraag niet
            path = re.sub(r"<[^>]+>", "1", rule.rule)
            for method in sorted(methods):
                response = await client.open(path, method=method, data='"x"', headers={"Content-Type": "application/json"})
                expected = self.BODY_EXEMPT.get(rule.rule, 400)
                if response.status_code != expected:
                    wrong.append(f"{method} {rule.rule} -> {response.status_code} (verwacht {expected})")
        self.assertEqual(wrong, [], "\n".join(wrong))


class SessionLifetimeTest(AuthPasswordTestCase):
    """Melding van 2026-11-09: "het systeem logt me regelmatig uit, zorg ervoor dat ik langdurig ingelogd kan blijven". De sessie
    (de cookie `ms_session`) liep na 24 uur af, ongeacht gebruik. Nu duurt hij 90 dagen (`MEALIESHOPPER_SESSION_DAYS`) en zet
    elke aanvraag met een sessie van meer dan een dag oud een verse cookie, zodat wie de app gebruikt ingelogd blijft."""

    NINETY_DAYS = 90 * 24 * 60 * 60

    def session_token(self, response):
        cookies = " ".join(response.headers.getlist("Set-Cookie"))
        found = re.search(r"ms_session=([^;]+)", cookies)
        return (found.group(1) if found else None), cookies

    async def test_2026_11_09_a_session_lasts_ninety_days_and_is_renewed_on_use(self):
        token, cookie = self.session_token(await self.setup_password())
        self.assertIn(f"Max-Age={self.NINETY_DAYS}", cookie)
        claims = jwt.decode(token, options={"verify_signature": False})
        self.assertEqual(claims["exp"] - claims["iat"], self.NINETY_DAYS)
        # Vandaag ingelogd: een gewone aanvraag zet geen nieuwe cookie.
        fresh = await self.client.get("/api/auth/status")
        self.assertTrue(fresh.get_json()["authenticated"])
        self.assertEqual(self.session_token(fresh), (None, ""))
        # Een sessie van twee dagen oud: de aanvraag krijgt een verse cookie met opnieuw 90 dagen, voor dezelfde gebruiker.
        old = jwt.encode(
            {**claims, "iat": claims["iat"] - 2 * 86400, "exp": claims["exp"] - 2 * 86400}, await auth.signing_secret(), algorithm="HS256"
        )
        client = self.new_client()
        renewed = await client.get("/api/auth/status", headers={"Cookie": f"ms_session={old}"})
        self.assertTrue(renewed.get_json()["authenticated"])
        new_token, new_cookie = self.session_token(renewed)
        self.assertIn(f"Max-Age={self.NINETY_DAYS}", new_cookie)
        self.assertIn("HttpOnly", new_cookie)
        new_claims = jwt.decode(new_token, options={"verify_signature": False})
        self.assertEqual((new_claims["sub"], new_claims["ep"]), (claims["sub"], claims["ep"]))
        self.assertGreaterEqual(new_claims["iat"], claims["iat"])
        # Een Bearer-token (AI-apps) krijgt geen cookie, en uitloggen wist de cookie zonder er een nieuwe overheen te zetten.
        bearer = await client.get("/api/auth/status", headers={"Authorization": f"Bearer {old}"})
        self.assertEqual(self.session_token(bearer), (None, ""))
        out = await client.post("/api/auth/logout", headers={"Cookie": f"ms_session={old}"})
        self.assertEqual(out.status_code, 200)
        cookies = out.headers.getlist("Set-Cookie")
        self.assertEqual(len(cookies), 1, cookies)
        self.assertIn("ms_session=;", cookies[0])

    async def test_2026_11_09_logout_revokes_the_session_and_renewal_keeps_what_was_checked(self):
        # Uit de beveiligingsreview van de fix: de verlenging neemt de sessieteller uit de gecontroleerde cookie mee (niet de
        # nieuwste uit de database), houdt dezelfde sessie-id en inlogtijd, stopt een jaar na de inlog, en uitloggen trekt de
        # sessie serverzijde in, ook de verlengde cookies van dezelfde sessie.
        token, _ = self.session_token(await self.setup_password())
        claims = jwt.decode(token, options={"verify_signature": False})
        self.assertEqual(claims["auth_time"], claims["iat"])
        self.assertEqual(len(claims["sid"]), 32)
        secret = await auth.signing_secret()
        old = jwt.encode({**claims, "iat": claims["iat"] - 2 * 86400, "exp": claims["exp"] - 2 * 86400}, secret, algorithm="HS256")
        client = self.new_client()
        with mock.patch.object(auth, "session_epoch", mock.AsyncMock(return_value=99)):
            renewed = await client.get("/api/auth/status", headers={"Cookie": f"ms_session={old}"})
        new_token, _ = self.session_token(renewed)
        new_claims = jwt.decode(new_token, options={"verify_signature": False})
        self.assertEqual((new_claims["ep"], new_claims["sid"], new_claims["auth_time"]), (claims["ep"], claims["sid"], claims["auth_time"]))
        # Een jaar na de inlog: de sessie geldt nog tot hij verloopt, maar wordt niet meer verlengd.
        aged_token = jwt.encode(
            {**claims, "iat": claims["iat"] - 2 * 86400, "exp": claims["exp"] - 2 * 86400, "auth_time": claims["iat"] - 400 * 86400},
            secret,
            algorithm="HS256",
        )
        aged = await client.get("/api/auth/status", headers={"Cookie": f"ms_session={aged_token}"})
        self.assertTrue(aged.get_json()["authenticated"])
        self.assertEqual(self.session_token(aged), (None, ""))
        # Uitloggen met de oude cookie: daarna zijn de oude en de verlengde cookie allebei ongeldig, een andere sessie niet.
        other_token, _ = self.session_token(
            await self.post("/api/auth/password/login", {"username": "admin", "password": PASSWORD}, self.new_client())
        )
        self.assertEqual((await client.post("/api/auth/logout", headers={"Cookie": f"ms_session={old}"})).status_code, 200)
        for name, cookie in (("oud", old), ("verlengd", new_token)):
            with self.subTest(name):
                self.assertEqual((await client.get("/api/mealplan?start=a&end=b", headers={"Cookie": f"ms_session={cookie}"})).status_code, 401)
                self.assertFalse((await client.get("/api/auth/status", headers={"Cookie": f"ms_session={cookie}"})).get_json()["authenticated"])
        self.assertTrue((await client.get("/api/auth/status", headers={"Cookie": f"ms_session={other_token}"})).get_json()["authenticated"])


class RecipeImportUrlTest(AppTestCase):
    """Melding van 2026-11-06: `POST /api/mealie/import` haalde elke opgegeven URL op, ook een adres op het eigen netwerk. Nu
    dezelfde hostnaamcontrole als de MCP-tool (urls.public_http_url)."""

    async def post(self, body: str):
        patcher = mock.patch.dict(os.environ, {"PASSKEY_AUTH_ENABLED": "false"})
        patcher.start()
        self.addCleanup(patcher.stop)
        client = self.client_for(create_app())
        return await client.post("/api/mealie/import", data=body, headers={"Content-Type": "application/json"})

    async def test_2026_11_06_importing_from_a_private_address_is_refused(self):
        from mealieshopper import mealie

        with mock.patch.object(mealie, "import_from_url", new_callable=mock.AsyncMock) as imp:
            response = await self.post('{"url": "http://mealie:9000/x"}')
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json()["error"], "Alleen een openbaar http(s)-adres kan worden geimporteerd.")
            self.assertEqual((await self.post('{"url": 5}')).status_code, 400)
            self.assertEqual((await self.post('{"url": "ftp://ah.nl/x"}')).status_code, 400)
        imp.assert_not_called()


@unittest.skipUnless(shutil.which("node"), "Node is niet geinstalleerd")
class OffersFiltersTest(unittest.TestCase):
    """Meldingen over de filters op de aanbiedingenpagina."""

    def test_2026_11_09_filters_stack_and_count(self):
        # "ik wil veel meer filters hier: /offers" (4.2.0): merk Dr. Oetker plus minstens 15 procent laat van drie aanbiedingen precies
        # de twee pizza's door, en de actieve chips noemen beide filters.
        offers = [
            {"id": "1", "brand": "Dr. Oetker", "title": "Pizza salami", "badge": {"percent": 15}, "family": {"key": "a", "packs": []}},
            {"id": "2", "brand": "Dr. Oetker", "title": "Pizza hawaii", "badge": {"percent": 20}, "family": {"key": "b", "packs": []}},
            {"id": "3", "brand": "Unox", "title": "Rookworst", "badge": {"percent": 50}, "family": {"key": "c", "packs": []}},
            {"id": "4", "brand": "Dr. Oetker", "title": "Brownies", "badge": {"percent": 10}, "family": {"key": "d", "packs": []}},
        ]
        filters = {
            "brands": ["Dr. Oetker"],
            "brandsOut": [],
            "categories": [],
            "categoriesOut": [],
            "bought": False,
            "minDiscount": 15,
            "maxUnitPrice": {"value": None, "unit": "kg"},
            "yearLow": False,
            "rare": False,
        }
        script = f"""{test_offers_scan_js.PRELUDE}
offersState.filters = {json.dumps(filters)};
const shown = offersFilteredWithFamilies({json.dumps(offers)});
const through = {json.dumps(offers)}.filter((o) => offersFilterMatch(o, offersState.filters)).length;
console.log(JSON.stringify({{ ids: shown.map((o) => o.id), chips: offersActiveFilterChips().map((c) => c.key), count: `${{through}} van ${{{len(offers)}}}` }}));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"ids": ["1", "2"], "chips": ["brand:Dr. Oetker", "minDiscount"], "count": "2 van 4"})

    def test_2026_11_09_hover_shows_the_full_history_and_purchases(self):
        # "met een hover wil ik direct de volledige prijshistorie en aankopen zien in een popup": de popup bij een aanbieding
        # bevat de kerncijfers, de grafiek en de aankopen, en de link naar de volledige pagina.
        offer = {"id": "514010", "title": "Dr. Oetker Casa di mama pizza salami", "brand": "Dr. Oetker", "unitSize": "390 g", "price": 3.65}
        product = {
            "store": "ah",
            "productId": "514010",
            "title": offer["title"],
            "purchases": [{"date": "2026-09-01", "price": 2.15}],
            "episodes": [],
        }
        script = f"""{test_offers_scan_js.PRELUDE}
console.log(JSON.stringify(offerPopupHtml({json.dumps(offer)}, {json.dumps(product)}, [])));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        html = json.loads(result.stdout)
        for marker in ('class="ohc-stats"', 'class="ohc-block"', 'class="ohc-table"', "/offers/history?product=514010"):
            self.assertIn(marker, html)


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class OfferCardLinksTest(unittest.TestCase):
    """Verzoek van 2026-11-09: "ik wil overigens dat klikken naar de prijsgeschiedenis pagina gaat daar. maak een winkel (e.g. AH)
    icoontje waarmee je wel direct naar de winkel gaat". De foto en de titel van een aanbieding gingen naar de winkel."""

    STUBS: str = """
const mdiIcon = (path) => '<svg data-icon="' + path + '"></svg>';
const MDI_IMAGE_OUTLINE = 'image'; const MDI_COMPARE_HORIZONTAL = 'compare'; const MDI_CHART_LINE = 'chart'; const MDI_STORE = 'store';
const storeImage = (url) => url; const storeDisplayName = () => 'Albert Heijn'; const offersOnlyStore = () => false;
const offerPriceLabelHtml = () => '';
"""

    def render(self, offer: dict) -> dict:
        names = ("offerThumb", "offerCardFoot", "offerTitleLink", "offerStoreLink")
        script = f"""{test_offers_scan_js.PRELUDE}
{chr(10).join(test_offers_scan_js.function_source(name) for name in names)}
{self.STUBS}
const offer = {json.dumps(offer)};
console.log(JSON.stringify({{ thumb: offerThumb(offer), title: offerTitleLink(offer), foot: offerCardFoot(offer), store: offerStoreLink(offer) }}));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_2026_11_09_photo_and_title_open_the_price_history_and_an_icon_opens_the_store(self):
        html = self.render(
            {"id": "234871", "title": "Mutti Pizzasaus aromatica", "image": "i.png", "url": "https://www.ah.nl/producten/product/wi234871"}
        )
        for part in ("thumb", "title"):
            self.assertIn('href="/offers/history?product=234871" data-route', html[part], part)
            self.assertNotIn("ah.nl", html[part], part)
            self.assertNotIn("_blank", html[part], part)
        store = html["store"]
        self.assertIn('href="https://www.ah.nl/producten/product/wi234871" target="_blank" rel="noopener noreferrer"', store)
        self.assertIn('aria-label="offers.history.open {"store":"Albert Heijn"}"', store, "het icoon heeft een naam voor een schermlezer")
        self.assertIn('data-icon="store"', store)
        self.assertIn(store, html["foot"], "het winkelicoon staat onderaan de kaart")
        row = test_offers_scan_js.function_source("offerProductRow")
        self.assertIn("offerTitleLink(offer)", row)
        self.assertIn("offerStoreLink(offer)", row, "ook in de compacte rij")
        self.assertIn("offerTitleLink(offer)", test_offers_scan_js.function_source("offerProductCard"))

    def test_2026_11_09_without_a_store_address_there_is_no_store_icon(self):
        html = self.render({"id": "folder:1", "title": "Alle Mutti", "image": "", "url": ""})
        self.assertEqual(html["store"], "")
        self.assertIn('href="/offers/history?product=folder:1" data-route', html["title"])


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class OfferPopupLegendTest(unittest.TestCase):
    """Melding van 2026-11-10: "in de popup mist de legenda van wat de dingen in de grafiek inhouden". De pagina Prijsgeschiedenis
    had de legenda onder de grafiek, de popup bij een aanbieding niet."""

    def test_2026_11_10_the_popup_has_the_legend_under_the_chart(self):
        offer = {"id": "234871", "title": "Mutti Pizzasaus aromatica", "price": 2.49}
        product = {
            "store": "ah",
            "productId": "234871",
            "title": offer["title"],
            "purchases": [{"date": "2026-03-07", "price": 1.87}],
            "episodes": [],
        }
        script = f"""{test_offers_scan_js.PRELUDE}
console.log(JSON.stringify(offerPopupHtml({json.dumps(offer)}, {json.dumps(product)}, [])));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        html = json.loads(result.stdout)
        self.assertIn('class="ohc-legend"', html)
        self.assertLess(html.index('class="ohc-block"'), html.index('class="ohc-legend"'), "onder de grafiek")
        self.assertLess(html.index('class="ohc-legend"'), html.index('class="ohc-table"'), "boven de aankopen")


class OfferPopupPassThroughTest(unittest.TestCase):
    """Melding van 2026-11-10: "met de huidige popup is het heel lastig om door te gaan naar het volgende product omdat de popup daar
    overheen gaat". Gekozen: de muis gaat door de popup heen, zodat de kaart eronder reageert en de popup daarheen verspringt."""

    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_2026_11_10_the_popup_has_no_buttons_or_links_and_the_dialog_keeps_them(self):
        # "haal die knoppen/links weg, die hebben geen nut nu": de popup is alleen om naar te kijken. Het venster op een aanraakscherm
        # houdt de verpakkingsknoppen en de link naar de volledige prijsgeschiedenis.
        offer = {"id": "234871", "title": "Mutti Pizzasaus aromatica", "unitSize": "388 ml", "price": 2.49}
        product = {"store": "ah", "productId": "234871", "title": offer["title"], "url": "https://www.ah.nl/x", "purchases": [], "episodes": []}
        packs = [{"productId": "509883", "unitSize": "210 g"}, {"productId": "234871", "unitSize": "388 ml"}]
        script = f"""{test_offers_scan_js.PRELUDE}
const args = [{json.dumps(offer)}, {json.dumps(product)}, {json.dumps(packs)}, "234871"];
console.log(JSON.stringify({{ popup: offerPopupHtml(...args, {{ preview: true }}), dialog: offerPopupHtml(...args) }}));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        html = json.loads(result.stdout)
        for marker in ("<a ", "<button", "data-popup-pack", "offer-popup__foot"):
            self.assertNotIn(marker, html["popup"], marker)
        self.assertIn('data-links="false"', html["popup"], "de kop zonder de link naar de winkel")
        self.assertIn('data-buttons="false"', html["popup"], "de grafiek zonder periodeknoppen")
        for marker in ("data-popup-pack", "offer-popup__foot", 'data-links="true"', 'data-buttons="true"'):
            self.assertIn(marker, html["dialog"], marker)
        source = (ROOT / "static" / "offers_history.js").read_text(encoding="utf-8")
        self.assertIn("const link = links && safeUrl(product.url)", source)
        self.assertIn("const buttons = withButtons && range.options.length", source)

    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_2026_11_10_the_popup_comes_fast_and_its_history_is_fetched_at_once(self):
        # "kunnen we de popup sneller maken? hij lijkt een vertraging te hebben": 400 ms wachten en dan pas de geschiedenis ophalen.
        # Nu haalt de app de geschiedenis op zodra de muis op de kaart komt, staat de popup er na 100 ms en verspringt hij in 40 ms.
        case = test_offers_scan_js.OffersScanNodeTest()
        found = case.popup_js(
            "let fetched = 0; const jsonFetch = () => { fetched += 1; return new Promise(() => {}); };"
            f"offersState.offers = [{json.dumps(case.POPUP_OFFER)}, {{ ...{json.dumps(case.POPUP_OFFER)}, id: '777' }}];"
            "const other = element('card2'); other.dataset.offer = '777'; const states = [];"
            "scheduleOfferPopup(anchor); states.push({ fetched, hidden: box.hidden });"
            "setTimeout(() => { states.push({ hidden: box.hidden, shown: offerPopup.id }); scheduleOfferPopup(other);"
            "  setTimeout(() => { states.push({ shown: offerPopup.id, fetched }); console.log(JSON.stringify(states)); }, OFFER_POPUP_SWITCH + 30);"
            "}, OFFER_POPUP_DELAY + 30);"
        )
        self.assertEqual(found, [{"fetched": 1, "hidden": True}, {"hidden": False, "shown": "514010"}, {"shown": "777", "fetched": 2}])
        js = (ROOT / "static" / "offers.js").read_text(encoding="utf-8")
        self.assertIn("const OFFER_POPUP_DELAY = 100;", js)
        self.assertIn("const OFFER_POPUP_SWITCH = 40;", js)

    def test_2026_11_10_the_mouse_goes_through_the_popup(self):
        css = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".offer-popup {\n  pointer-events: none;\n}", css, "de kaart onder de popup blijft aan te wijzen")
        self.assertNotIn(".offer-popup:focus-within", css, "er valt in de popup niets meer te klikken")
        self.assertNotIn(
            "pointer-events", css[css.index(".offer-popup__dialog") :].split("}")[0], "het venster op een aanraakscherm blijft gewoon klikbaar"
        )


class OfferCartQuantityTest(test_ah_orders.AhOrdersTestCase):
    """Verzoek van 2026-11-10: "is er ook een mogelijkheid om het product direct aan het winkelwagentje toe te voegen en/of direct te
    zien wat er al in de winkelwagen zit? (i.e. aantallen invulveld met +/- erbij)". Het AH-mandje is de boodschappenlijst: het
    aantal in de PATCH vervangt wat er stond en 0 haalt de regel weg (gemeten bij AH op 2026-11-10)."""

    LIST: dict = {
        "id": "x",
        "items": [test_ah_orders.shopping_entry("Halfvolle melk", 2), {"type": "FREE_TEXT", "description": "Bloemen", "quantity": 1}],
    }

    async def test_2026_11_10_the_cart_gives_the_quantity_per_product(self):
        with mock.patch.object(ah, "_get_json", return_value=self.LIST):
            cart = (await self.client.get("/api/ah/cart")).get_json()
        self.assertEqual([(item["id"], item["quantity"], item["title"]) for item in cart["items"]], [("111", 2, "Halfvolle melk")])
        self.assertEqual(cart["totalCount"], 3, "de vrije tekstregel telt mee in het totaal")
        self.assertEqual((await self.client.get("/api/ah/basket")).get_json()["itemCount"], 2, "het tabblad Mandje loopt mee")

    async def test_2026_11_10_a_quantity_is_set_exactly_and_zero_removes(self):
        for quantity, answer, expected in (
            (3, {"items": [test_ah_orders.shopping_entry("Halfvolle melk", 3)]}, [("111", 3)]),
            (0, {"items": []}, []),
        ):
            with mock.patch.object(ah, "get_user_token", return_value="tok"), served(httpx.Response(200, json=answer)) as patch:
                response = await self.client.put("/api/ah/cart/items/111", json={"quantity": quantity, "title": "Halfvolle melk"})
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertEqual(patch.calls.last.request.method, "PATCH")
            sent = sent_json(patch.calls.last)["items"]
            self.assertEqual(
                [(line["productId"], line["quantity"], line["description"]) for line in sent], [(111, quantity, "Halfvolle melk")], "0 blijft 0"
            )
            self.assertEqual([(item["id"], item["quantity"]) for item in response.get_json()["items"]], expected)
            self.assertEqual((await self.client.get("/api/ah/basket")).get_json()["itemCount"], len(expected))

    async def test_2026_11_10_a_wrong_quantity_never_reaches_ah(self):
        with mock.patch.object(ah, "get_user_token", return_value="tok"), served(httpx.Response(200, json={})) as patch:
            for quantity in (-1, 100, "veel", 1.5, True, None):
                response = await self.client.put("/api/ah/cart/items/111", json={"quantity": quantity})
                self.assertEqual(response.status_code, 400, quantity)
            self.assertEqual((await self.client.put("/api/ah/cart/items/geen-getal", json={"quantity": 1})).status_code, 400)
        self.assertEqual(patch.calls.call_count, 0)

    async def test_2026_11_10_an_open_order_at_ah_gives_a_readable_error(self):
        refused = httpx.Response(412, text='{"status":412,"message":"Server in order mode"}')
        with mock.patch.object(ah, "get_user_token", return_value="tok"), served(refused):
            response = await self.client.put("/api/ah/cart/items/111", json={"quantity": 1})
        self.assertEqual(response.status_code, 424)
        self.assertIn("order", response.get_json()["error"].lower())


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class OfferLabelsSayItOnceTest(unittest.TestCase):
    """Melding van 2026-11-10: "deze tags lijken redundant?" bij een kaart met "Laagste in 12 mnd" en "Laagste prijs in een jaar"."""

    def labels(self, offer: dict) -> list:
        script = f"""{test_offers_scan_js.PRELUDE}
const offer = {json.dumps(offer)};
console.log(JSON.stringify([offerPriceLabel(offer), offerYearLowLine(offer)].map((label) => label && label.text)));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_2026_11_10_a_card_names_the_lowest_price_of_the_year_once(self):
        lowest: dict = {"status": "lowest", "month": "2026-09", "above": 0.0}
        above: dict = {"status": "above", "month": "2026-09", "above": 0.5, "price": 1.79}
        for kind in ("lowest_12m", "lowest_6m"):
            self.assertEqual(self.labels({"priceLabel": {"kind": kind}, "yearLow": lowest}), [None, "offers.label.year_low"], kind)
            found = self.labels({"priceLabel": {"kind": kind}, "yearLow": above})
            self.assertIsNone(found[0], "geen groen label naast 'boven de laagste van het jaar'")
            self.assertIn("offers.label.year_above", found[1])
            # Zonder een jaar aan prijzen uit alle bronnen blijft het label uit de geschiedenis het enige oordeel.
            self.assertEqual(self.labels({"priceLabel": {"kind": kind}, "yearLow": {"status": "unknown"}}), [f"offers.label.{kind}", None])
        self.assertEqual(self.labels({"priceLabel": {"kind": "lowest_ever"}, "yearLow": lowest}), ["offers.label.lowest_ever", None])
        self.assertIsNone(self.labels({"priceLabel": {"kind": "lowest_ever"}, "yearLow": above})[0])


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class OfferFilterListsTest(unittest.TestCase):
    """Verzoek van 2026-11-10: "de filters moeten veel beter dan ze nu zijn. voor merken wil ik een lijst met alle merken en een
    zoekveld erboven. merk filters moeten +/- hebben voor include/exclude. daarnaast wil ik een infinite scroll", met erbij: "ik wil
    de categorieen net als de merken ook links in het filtermenu" en "ik wil het aantal matchende producten er ook direct bij hebben
    in die lijst. daarop gesorteerd"."""

    OFFERS: list = [
        {"id": "1", "brand": "Mutti", "category": "sauzen_conserven", "title": "Pizzasaus"},
        {"id": "2", "brand": "Mutti", "category": "sauzen_conserven", "title": "Passata"},
        {"id": "3", "brand": "Lenor", "category": "huishouden", "title": "Geurbooster"},
        {"id": "4", "brand": "AH", "category": "vlees", "title": "Gehakt"},
        {"id": "5", "brand": "AH", "category": "vlees", "title": "Kipfilet"},
        {"id": "6", "brand": "AH", "category": "huishouden", "title": "Vaatwastabletten"},
    ]

    def run_js(self, body: str) -> dict:
        names = ("offersPersonalOnly", "offersBase", "offersCategoryCounts")
        facets = (ROOT / "static" / "offers_facets.js").read_text(encoding="utf-8")
        script = f"""{test_offers_scan_js.PRELUDE}
{chr(10).join(test_offers_scan_js.function_source(name) for name in names)}
const OFFERS_FILTERS_KEY = 'ms-offers-filters';
const saved = {{}};
const localStorage = {{ getItem: (key) => saved[key] || null, setItem: (key, value) => {{ saved[key] = value; }} }};
const categoryLabel = (id) => 'cat ' + id;
const offerSearchText = (offer) => foldText(offer.title + ' ' + offer.brand);
const mdiIcon = (path) => '<svg data-icon="' + path + '"></svg>'; const MDI_PLUS = 'plus'; const MDI_MINUS = 'minus';
const $ = () => ({{ addEventListener: () => {{}} }});
{test_order_views.FACETS}
{facets}
Object.assign(offersState, {{ offers: {json.dumps(self.OFFERS)}, search: '', goodOnly: false, personalOnly: false, personal: null }});
const fresh = (extra) => {{ offersState.filters = {{ ...offersEmptyFilters(), ...extra }}; return offersState.filters; }};
const ids = () => offersFilteredWithFamilies(offersBase()).map((offer) => offer.id);
{body}"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_2026_11_10_plus_shows_only_those_and_minus_always_hides(self):
        found = self.run_js("""
const out = {};
fresh({ brands: ['Mutti', 'Lenor'] }); out.plus = ids();
fresh({ brandsOut: ['AH'] }); out.minus = ids();
fresh({ brands: ['AH'], categoriesOut: ['huishouden'] }); out.both = ids();
fresh({ categories: ['vlees', 'huishouden'], brandsOut: ['Lenor'] }); out.categories = ids();
fresh({ brands: ['Lenor'], brandsOut: ['Lenor'] }); out.minusWins = ids();
out.chips = (fresh({ brands: ['Mutti'], brandsOut: ['Lenor'], categories: ['vlees'], categoriesOut: ['huishouden'] }), offersActiveFilterChips().map((chip) => [chip.key, chip.label]));
console.log(JSON.stringify(out));
""")
        self.assertEqual(found["plus"], ["1", "2", "3"], "meerdere plussen: een van deze")
        self.assertEqual(found["minus"], ["1", "2", "3"])
        self.assertEqual(found["both"], ["4", "5"])
        self.assertEqual(found["categories"], ["4", "5", "6"])
        self.assertEqual(found["minusWins"], [])
        self.assertEqual(
            found["chips"],
            [
                ["cat:vlees", "cat vlees"],
                ["catOut:huishouden", 'offers.filters.excluded {"name":"cat huishouden"}'],
                ["brand:Mutti", "Mutti"],
                ["brandOut:Lenor", 'offers.filters.excluded {"name":"Lenor"}'],
            ],
        )

    def test_2026_11_10_the_lists_show_the_count_sorted_by_it_with_the_chosen_ones_on_top(self):
        found = self.run_js("""
const rows = (facet, search) => offerFacetRows(facet, facet === 'brand' ? offersBrandCounts(offersBase()) : offersCategoryCounts(offersBase()), offersFilters(), search).map((row) => [row.value, row.count, row.mode]);
const out = {};
fresh({}); out.brands = rows('brand'); out.categories = rows('category');
fresh({ brandsOut: ['Lenor'], brands: ['Verdwenen'] }); out.active = rows('brand');
fresh({ categories: ['vlees'] }); out.withCategory = rows('brand'); out.categoryKeepsItsOwnCounts = rows('category');
fresh({}); out.search = rows('brand', 'mut'); out.none = rows('brand', 'zzz');
offersState.search = 'gehakt'; out.pageSearch = rows('brand'); offersState.search = '';
out.html = offerFacetRowHtml('category', { value: 'vlees', label: 'Vlees', count: 2, mode: 'out' });
console.log(JSON.stringify(out));
""")
        self.assertEqual(found["brands"], [["AH", 3, ""], ["Mutti", 2, ""], ["Lenor", 1, ""]], "op aantal, meeste eerst")
        self.assertEqual(found["categories"], [["huishouden", 2, ""], ["sauzen_conserven", 2, ""], ["vlees", 2, ""]])
        self.assertEqual(
            found["active"], [["Lenor", 1, "out"], ["Verdwenen", 0, "in"], ["AH", 3, ""], ["Mutti", 2, ""]], "gekozen bovenaan, ook met 0"
        )
        self.assertEqual(found["withCategory"], [["AH", 2, ""]], "het aantal is wat er met de andere filters over is")
        self.assertEqual(found["categoryKeepsItsOwnCounts"], [["vlees", 2, "in"], ["huishouden", 2, ""], ["sauzen_conserven", 2, ""]])
        self.assertEqual(found["search"], [["Mutti", 2, ""]], "het zoekveld boven de merken")
        self.assertEqual(found["none"], [])
        self.assertEqual(found["pageSearch"], [["AH", 1, ""]], "het zoekveld van de pagina telt mee")
        for marker in (
            'data-facet="category"',
            'data-value="vlees"',
            'data-mode="in" aria-pressed="false"',
            'data-mode="out" aria-pressed="true"',
            "is-out",
            "offers.filters.include",
            "offers.filters.exclude",
            ">2</span>",
        ):
            self.assertIn(marker, found["html"], marker)

    def test_2026_11_10_a_second_click_clears_and_saved_brand_filters_become_plus(self):
        found = self.run_js("""
const filters = fresh({});
const steps = [];
const state = () => [filters.brands.slice(), filters.brandsOut.slice()];
offerFacetToggle(filters, 'brand', 'Mutti', 'in'); steps.push(state());
offerFacetToggle(filters, 'brand', 'Mutti', 'out'); steps.push(state());
offerFacetToggle(filters, 'brand', 'Mutti', 'out'); steps.push(state());
saved['ms-offers-filters:ah'] = JSON.stringify({ brands: ['Unox'], minDiscount: 20 });
const old = offersLoadFilters('ah');
console.log(JSON.stringify({ steps, old: [old.brands, old.brandsOut, old.categories, old.categoriesOut, old.minDiscount] }));
""")
        self.assertEqual(found["steps"], [[["Mutti"], []], [[], ["Mutti"]], [[], []]])
        self.assertEqual(found["old"], [["Unox"], [], [], [], 20])

    def test_2026_11_10_the_list_loads_further_by_itself_and_only_adds_the_new_rows(self):
        names = ("renderOfferGrid", "offersShowMore", "offersAutoMore")
        script = f"""{test_offers_scan_js.PRELUDE}
{chr(10).join(test_offers_scan_js.function_source(name) for name in names)}
const OFFER_ROWS = 3; const OFFER_COMPACT_ROWS = 8; const OFFERS_MORE_AHEAD = 800;
const all = Array.from({{ length: 60 }}, (_, index) => ({{ id: String(index) }}));
const offersFiltered = () => all;
const offerProductRow = (offer) => '<r' + offer.id + '>'; const offerRowHead = () => '<head>'; const offerColumns = () => 4;
const writes = [];
const grid = {{ classList: {{ toggle: () => {{}} }}, set innerHTML(html) {{ writes.push(['all', (html.match(/<r/g) || []).length]); }}, insertAdjacentHTML: (where, html) => writes.push(['add', (html.match(/<r/g) || []).length]) }};
let top = 100; let visible = true;
const button = {{ hidden: false, get offsetParent() {{ return visible ? {{}} : null; }}, getBoundingClientRect: () => ({{ top }}) }};
const $ = (selector) => (selector === '#offers-more' ? button : grid);
const window = {{ innerHeight: 900 }};
let watched = 0; const offersWatchMore = () => {{ watched += 1; }};
Object.assign(offersState, {{ view: 'compact', rows: OFFER_ROWS, shown: 0 }});
renderOfferGrid();
offersShowMore();
const afterOne = {{ writes: writes.slice(), shown: offersState.shown, hidden: button.hidden, watched }};
visible = false; offersAutoMore(); const closedPage = offersState.shown;
visible = true; top = 5000; offersAutoMore(); const farAway = offersState.shown;
top = 100; offersAutoMore();
console.log(JSON.stringify({{ afterOne, closedPage, farAway, end: {{ shown: offersState.shown, hidden: button.hidden, writes: writes.length }} }}));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        found = json.loads(result.stdout)
        self.assertEqual(
            found["afterOne"],
            {"writes": [["all", 24], ["add", 24]], "shown": 48, "hidden": False, "watched": 1},
            "de tweede lading komt erbij, de eerste blijft staan",
        )
        self.assertEqual(found["closedPage"], 48, "een pagina die niet open staat laadt niets")
        self.assertEqual(found["farAway"], 48, "het einde is nog ver: niets")
        self.assertEqual(found["end"], {"shown": 60, "hidden": True, "writes": 3}, "bij het einde in de buurt tot de lijst op is")
        template = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="offers-filter-brand-search"', template)
        self.assertIn('<ul class="offer-facet offer-facet--scroll" id="offers-filter-brands"></ul>', template)
        css = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
        self.assertIn("body:has(.panel.is-active #offers-items.is-active) .shell {\n    max-width: none;", css, "het overzicht is schermbreed")


# 2026-11-10: "kijk over het hele systeem breed. ik wil dezelfde filters overal inzetten waar nuttig". Gekozen: een bestelling,
# bestellingen doorzoeken, de prijsgeschiedenis en Aanbiedingen > Recepten. Overal dezelfde lijst (static/facets.js): per regel
# een plus (alleen deze), een min (deze niet, dat wint) en het aantal, op dat aantal gesorteerd met de gekozen regels bovenaan.
FACET_PANELS: tuple[str, ...] = ("order-facets", "purchase-facets", "offers-history-facets", "offers-course-facets")


class FiltersEverywhereTest(unittest.TestCase):
    def test_2026_11_10_every_page_has_the_panel_and_the_shared_list_loads_first(self):
        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        for panel in FACET_PANELS:
            self.assertEqual(len(re.findall(rf'<details class="facet-panel" id="{panel}" data-facet-panel="\w+"', html)), 1, panel)
        scripts = re.findall(r"filename='([\w/]+\.js)'", html)
        for later in ("offers_facets.js", "orders.js", "order_views.js", "offers.js", "offers_history.js"):
            self.assertLess(scripts.index("facets.js"), scripts.index(later), later)

    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_2026_11_10_an_order_filters_on_category_and_brand_and_counts_with_the_other_list(self):
        found = test_order_views.OrderViewsNodeTest.run_js(
            self,
            """
const lines = [line("vis", 1, 2, 0, { brand: "AH", title: "Zalm" }), line("vis", 1, 3, 0, { brand: "Fish Tales", title: "Tonijn" }),
  line("zuivel_eieren", 1, 1, 0, { brand: "AH", title: "Melk" }), line("zuivel_eieren", 1, 1, 0, { brand: "", title: "Eieren" })];
const sel = (shown = [], hidden = []) => ({ shown, hidden });
const titles = (facets) => orderFilter(lines, [], facets).map((item) => item.title);
const rows = orderFacetRows(lines, { category: sel(["vis"]), brand: sel() }, "");
console.log(JSON.stringify({
  plus: titles({ category: sel(["vis"]), brand: sel() }),
  minus: titles({ category: sel(), brand: sel([], ["AH"]) }),
  both: titles({ category: sel(["vis"]), brand: sel([], ["AH"]) }),
  search: orderFilter(lines, ["zalm"], { category: sel([], ["vis"]), brand: sel() }).length,
  categories: rows.category.map((row) => [row.value, row.count, row.mode]),
  brands: rows.brand.map((row) => [row.value, row.count]),
  found: orderFacetRows(lines, orderFacetsEmpty(), "fish").brand.map((row) => row.value),
}));
""",
        )
        self.assertEqual(found["plus"], ["Zalm", "Tonijn"])
        self.assertEqual(found["minus"], ["Tonijn", "Eieren"], "een regel zonder merk valt niet weg met een min op een ander merk")
        self.assertEqual((found["both"], found["search"]), (["Tonijn"], 0))
        self.assertEqual(found["categories"], [["vis", 2, "in"], ["zuivel_eieren", 2, ""]], "de eigen keuze telt niet mee in de eigen lijst")
        self.assertEqual(found["brands"], [["AH", 1], ["Fish Tales", 1]], "de merken tellen binnen de gekozen categorie")
        self.assertEqual(found["found"], ["Fish Tales"], "het zoekveld boven de merken")

    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_2026_11_10_the_purchase_search_narrows_to_the_found_products(self):
        orders = test_order_views.ORDERS
        script = f"""{test_order_views.FACETS}
const ordersState = {{ query: "cola", products: {{ shown: [], hidden: ["Pepsi"] }}, hits: {{
  products: [{{ product: "Coca-Cola", times: 5 }}, {{ product: "Pepsi", times: 2 }}],
  occurrences: [{{ product: "Coca-Cola", id: "1", source: "bestelling" }}, {{ product: "Pepsi", id: "2", source: "bestelling" }},
    {{ product: "Coca-Cola", id: "3", source: "kassabon" }}] }} }};
{test_order_views.function_source("purchaseProductRows", orders)}
{test_order_views.function_source("purchaseHits", orders)}
const out = {{ rows: purchaseProductRows().map((row) => [row.value, row.count, row.mode]), minus: [...purchaseHits().keys()] }};
ordersState.products = {{ shown: ["Pepsi"], hidden: [] }};
out.plus = [...purchaseHits().keys()];
console.log(JSON.stringify(out));"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        found = json.loads(result.stdout)
        self.assertEqual(found["rows"], [["Pepsi", 2, "out"], ["Coca-Cola", 5, ""]], "wat gekozen is staat bovenaan, daarna op aantal")
        self.assertEqual((found["minus"], found["plus"]), (["order:1", "receipt:3"], ["order:2"]))


class FiltersEverywhereHistoryTest(PricesCase):
    PRODUCTS: tuple[tuple[str, str, str], ...] = (
        ("1", "Unox Rookworst", "Unox"),
        ("2", "Unox Tomatensoep", "Unox"),
        ("3", "AH Halfvolle melk", "AH"),
    )

    async def filtered(self, **chosen):
        return await prices.history("ah", "", 50, **chosen)

    async def test_2026_11_10_the_price_history_filters_and_counts_brands_and_categories(self):
        await prices.record(
            "ah", [{"id": pid, "title": title, "price": 2.0, "unitSize": "500 g", "brand": brand} for pid, title, brand in self.PRODUCTS]
        )
        category = {pid: offer_categories.offer_category("ah", title) for pid, title, _ in self.PRODUCTS}
        ids = lambda data: sorted(product["productId"] for product in data["products"])  # noqa: E731
        plain = await self.filtered()
        self.assertEqual((plain["total"], plain["facets"]["brands"]), (3, [{"value": "Unox", "count": 2}, {"value": "AH", "count": 1}]))
        self.assertEqual(sum(row["count"] for row in plain["facets"]["categories"]), 3)
        unox = await self.filtered(brands=["Unox"])
        self.assertEqual((ids(unox), unox["total"]), (["1", "2"], 2))
        self.assertEqual(unox["facets"]["brands"], plain["facets"]["brands"], "de eigen keuze telt niet mee in de eigen lijst")
        self.assertEqual(
            {row["value"] for row in unox["facets"]["categories"]}, {category["1"], category["2"]}, "de categorieen tellen binnen het merk"
        )
        self.assertEqual(ids(await self.filtered(brands_out=["Unox"])), ["3"])
        self.assertEqual(ids(await self.filtered(brands=["Unox"], brands_out=["Unox"])), [], "de min wint")
        self.assertEqual(ids(await self.filtered(categories=[category["3"]])), sorted(pid for pid in category if category[pid] == category["3"]))
        self.assertEqual(ids(await self.filtered(categories_out=[category["3"]])), sorted(pid for pid in category if category[pid] != category["3"]))
        pinned = await prices.history("ah", "", 50, pin="3", brands=["Unox"])
        self.assertEqual(ids(pinned), ["1", "2", "3"], "het product uit het adres blijft staan")
        self.assertEqual((await prices.history("ah", "", 50, product="3"))["facets"], {}, "de hover vraagt een product, zonder lijsten")
        client = self.client_for(create_app())
        reply = (await client.get("/api/prices/history?store=ah&brand=Unox&brand=AH&brand_out=AH")).get_json()
        self.assertEqual(ids(reply), ["1", "2"])

    def test_2026_11_10_the_brand_list_is_capped_but_keeps_what_is_chosen(self):
        values = [f"merk{index:03d}" for index in range(prices.FACET_BRANDS + 5)]
        chosen = prices._Choice.of([values[-1]], None)
        rows = prices._facet_counts(values, chosen, prices.FACET_BRANDS)
        self.assertEqual(len(rows), prices.FACET_BRANDS + 1)
        self.assertEqual(rows[-1], {"value": values[-1], "count": 1})


class FiltersEverywhereCoursesTest(test_offers.TempDataDirTest):
    index = test_offers.SuggestionsTest.index
    course_setup = test_offers.SuggestionsTest.course_setup

    def test_2026_11_10_recipe_suggestions_take_courses_to_show_and_to_hide(self):
        self.course_setup()
        ids = lambda **chosen: sorted(recipe["id"] for recipe in run(offers.suggest("ah", **chosen))["recipes"])  # noqa: E731
        self.assertEqual(ids(courses=["ontbijt", "overig"]), ["b", "c"])
        self.assertEqual(ids(courses_out=["ontbijt"]), ["a", "c"])
        self.assertEqual(ids(courses=["ontbijt"], courses_out=["ontbijt"]), [], "de min wint")
        data = run(offers.suggest("ah", courses_out=["ontbijt"]))
        self.assertEqual((data["total"], len(data["courses"])), (2, 3), "de aantallen per soort blijven die van alle voorstellen")
        with self.assertRaises(ValueError):
            run(offers.suggest("ah", courses=["pannenkoek"]))


class TwoNumbersOneProductTest(PricesCase):
    """2026-11-10: "dit kan niet kloppen: ik koop die soort brood regelmatig dus er zouden meer bestellingen moeten zijn. en het is
    met regelmaat in de aanbieding" (AH Les pains triomphe heel, 1 keer gekocht in de popup).

    AH voert het brood onder twee nummers: 230786 (waar de kassabon "LP TRIOMPHE" naar wijst) en 446408 (de webwinkel en de bonus).
    Zelfde naam, merk en verpakking: een product. En de folder noemt de lijn "Alle AH Bakkersbrood Les Pains heel", met een woord
    dat niet in de productnaam staat maar wel de categorie noemt.
    """

    NAME: str = "AH Les pains triomphe heel"

    async def asyncSetUp(self) -> None:
        for number, back in enumerate((40, 30, 20)):
            self.ah_receipt(f"R{number}", f"{days(-back)}T12:00:00", (794881, "LP TRIOMPHE", 1, 2.39, 2.39))
        with closing(db(ah_orders)) as conn, conn:
            conn.execute(
                "INSERT INTO ah_receipt_products (receipt_product_id, product_id, title, checked_at, brand, unit_size) "
                "VALUES (794881, 230786, ?, 'x', 'AH', 'per stuk')",
                (self.NAME,),
            )
        await self.ah_order(101, "delivered", days(-10), order_item(446408, self.NAME, 2.39, "per stuk"))

    async def test_2026_11_10_purchases_under_the_other_number_count_for_the_product(self) -> None:
        found: dict = await prices.history("ah", "triomphe", 50, today=TODAY)
        self.assertEqual([product["productId"] for product in found["products"]], ["446408"], "een rij, onder het nummer met de nieuwste gegevens")
        self.assertEqual((found["total"], found["products"][0]["timesBought"]), (1, 4))
        self.assertEqual([purchase["date"] for purchase in found["products"][0]["purchases"]], [days(-40), days(-30), days(-20), days(-10)])
        for asked in ("446408", "230786"):  # de popup en een link vragen een nummer: dat nummer krijgen ze, met alle aankopen
            product: dict = (await prices.history("ah", "", 5, today=TODAY, product=asked))["products"][0]
            self.assertEqual((product["productId"], product["timesBought"]), (asked, 4))
        self.assertEqual(await prices.bought_ids("ah", TODAY) & {"446408", "230786"}, {"446408", "230786"})

    async def test_2026_11_10_an_old_order_with_the_name_in_singular_is_the_same_bread(self) -> None:
        # "ook dan kan het niet kloppen. ik heb dit zowel in de winkel met een bon gekocht als online via een bestelling": de
        # bevestigingsmails van 2022 noemen het "AH Les pain triomphe heel", een keer met "online" erachter.
        with closing(db(price_import)) as conn, conn:
            conn.executemany(
                "INSERT INTO imported_purchases (store, order_ref, position, day, title, quantity, paid, regular, imported_at) "
                "VALUES ('ah', ?, 1, ?, ?, 1, 2.39, 2.39, 'x')",
                (
                    ("M1", "2022-05-31", "AH Les pain triomphe heel"),
                    ("M2", "2022-12-14", "AH Les pain triomphe heel online"),
                    ("M3", "2023-02-11", "AH Les pain triomphe blanc heel"),
                ),
            )
        found: dict = await prices.history("ah", "triomphe", 50, today=TODAY)
        bought: dict[str, int] = {product["productId"]: product["timesBought"] for product in found["products"]}
        self.assertEqual(bought, {"446408": 6, "import:ah les pain triomphe blanc heel": 1}, "het witte brood is een ander product")

    async def test_2026_11_10_another_pack_with_the_same_name_stays_its_own_product(self) -> None:
        await self.ah_order(102, "delivered", days(-5), order_item(999, self.NAME, 1.29, "400 g"))
        found: dict = await prices.history("ah", "triomphe", 50, today=TODAY)
        self.assertEqual(sorted(product["productId"] for product in found["products"]), ["446408", "999"])

    def test_2026_11_10_a_leaflet_word_naming_the_category_may_be_missing_from_the_name(self) -> None:
        index = line_offers.LineIndex(
            [
                ("folder:1", "Folder: Alle AH Bakkersbrood Les Pains heel"),
                ("folder:2", "Folder: Alle AH Bakkersbrood"),
                ("folder:3", "Folder: AH Les Pains heel"),
                ("folder:4", "Folder: AH Bakkersbrood Les Pains half"),
                ("folder:5", "Folder: Alle AH Bakkersbrood tijgerbrood heel"),
                ("folder:6", "Folder: AH Tijgerbrood heel"),
            ]
        )
        bread: frozenset[str] = line_offers.category_words("brood_bakkerij")
        self.assertEqual(bread, {"brood", "bakkerij"})
        self.assertEqual(index.lines_for(["ah les pains triomphe heel ah"], (), bread), ["folder:1", "folder:3"])
        self.assertEqual(index.lines_for(["ah les pains triomphe heel ah"]), ["folder:3"], "zonder categorie blijft de regel streng")
        self.assertEqual(index.lines_for(["ah les pains triomphe heel ah"], (), line_offers.category_words("kaas_vleeswaren")), ["folder:3"])
        self.assertEqual(line_offers.category_words("vis"), frozenset(), "een kort woord zegt te weinig")


class OfferPerWeightTest(PricesCase):
    # 2026-11-10: "daar klopt niets van, het is geen 90% korting". AH Greenfields Runder riblap, ca. 755 g, "per 100 GRAM voor
    # 1.59": AH geeft 1,59 (de prijs per 100 gram) door als prijs van het product, naast 15,49 voor het hele pak.
    LABEL = "per 100 GRAM voor \u20ac1.59"

    def item(self, size):
        return {
            "webshopId": 3994,
            "title": "AH Greenfields Runder riblap",
            "salesUnitSize": size,
            "currentPrice": 1.59,
            "priceBeforeBonus": 15.49,
            "discountLabels": [{"defaultDescription": self.LABEL}],
        }

    def test_2026_11_10_a_price_per_100_gram_becomes_the_price_of_the_pack(self):
        product = ah._bonus_product(self.item("ca. 755 g"))
        self.assertEqual((product["price"], product["priceBefore"]), (12.0, 15.49), "1,59 per 100 gram op 755 gram")
        loose = ah._bonus_product(self.item("per stuk"))
        self.assertEqual((loose["price"], loose["priceBefore"]), (1.59, None), "zonder gewicht geen gewone prijs van het pak ernaast")
        plain = ah._bonus_product({**self.item("ca. 755 g"), "discountLabels": [{"defaultDescription": "voor 1.59"}]})
        self.assertEqual((plain["price"], plain["priceBefore"]), (1.59, 15.49), "een gewone prijsverlaging blijft zoals AH hem noemt")
        self.assertEqual(deals.parse_mechanic("2 voor 5,00")["type"], deals.X_FOR_Y)
        self.assertEqual(deals.parse_mechanic("Per 100 gram")["type"], deals.UNKNOWN, "zonder bedrag is het geen prijs per gewicht")
        self.assertEqual(deals.measure_priced("per kilo voor 9,99", "500 g", 9.99), 5.0)
        self.assertIsNone(deals.measure_priced(self.LABEL, "ca. 755 g", 12.0), "een prijs die al van het pak is blijft staan")

    async def test_2026_11_10_rows_stored_with_the_price_per_100_gram_are_repaired(self):
        async with offers._connect() as conn:
            await conn.execute(
                "INSERT INTO offers (store, product_id, position, title, unit_size, price, price_before, promo_label) VALUES ('ah', '3994', 1, 'Riblap', 'ca. 755 g', 1.59, 15.49, ?)",
                (self.LABEL,),
            )
            for product_id, size, price in (("3994", "ca. 755 g", 1.59), ("4002", "per stuk", 1.59), ("3996", "ca. 700 g", 11.13)):
                await conn.execute(
                    "INSERT INTO offer_history (store, product_id, title, unit_size, price, price_before, promo_label, first_seen, last_seen) "
                    "VALUES ('ah', ?, 'Vlees', ?, ?, 15.49, ?, '2026-11-10T04:04:41+00:00', '2026-11-10T04:04:41+00:00')",
                    (product_id, size, price, self.LABEL),
                )
            await conn.commit()
            await offers._repair_measure_prices(conn)
            current = [row["price"] for row in await conn.execute_fetchall("SELECT price FROM offers")]
            history = {row["product_id"]: row["price"] for row in await conn.execute_fetchall("SELECT product_id, price FROM offer_history")}
        self.assertEqual(current, [12.0])
        self.assertEqual(history, {"3994": 12.0, "4002": 1.59, "3996": 11.13})


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class OfferCartStepperTest(unittest.TestCase):
    """Hetzelfde verzoek van 2026-11-10, het scherm: op de kaart het aantal dat al in het mandje zit, met min, een veld en plus."""

    HARNESS: str = """
const escapeHtml = (value) => String(value);
const t = (key, params) => key + (params ? ' ' + JSON.stringify(params) : '');
const mdiIcon = (path) => '<svg data-icon="' + path + '"></svg>'; const MDI_MINUS = 'minus'; const MDI_PLUS = 'plus';
const state = { linkedStores: { picnic: false, crisp: true } };
const document = { activeElement: null };
const makeBox = (id) => { const input = { value: '', classList: { contains: () => true } }; const classes = new Set();
  return { dataset: { cart: id }, hidden: true, input, classes, classList: { toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)) }, querySelector: () => input }; };
const boxes = [makeBox('111'), makeBox('222')];
const messages = [];
const message = (target, text) => messages.push(text);
const $ = () => ({ querySelectorAll: () => boxes, addEventListener: () => {} });
const offerById = (id) => ({ id, title: 'Product ' + id });
const calls = []; let answers = [];
const jsonFetch = (url, options) => { calls.push({ url, method: (options && options.method) || 'GET', body: options && options.body ? JSON.parse(options.body) : null });
  const answer = answers.shift(); return answer instanceof Error ? Promise.reject(answer) : Promise.resolve(answer); };
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const shown = () => boxes.map((box) => [box.dataset.cart, box.hidden, box.input.value, box.classes.has('offer-cart--empty')]);
"""

    def run_js(self, body: str) -> dict:
        source = (ROOT / "static" / "offers_cart.js").read_text(encoding="utf-8")
        script = f"{self.HARNESS}\n{source}\n(async () => {{ {body} }})();"
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_2026_11_10_the_card_shows_what_is_in_the_basket_and_three_clicks_are_one_request(self):
        found = self.run_js("""
const before = offerCartControl({ id: '111', title: 'Melk' });
answers = [{ items: [{ id: 111, quantity: 2 }] }, { items: [{ id: '111', quantity: 2 }, { id: '222', quantity: 3 }] }];
await loadOfferCart('ah');
const loaded = shown();
const html = offerCartControl({ id: '111', title: 'Melk' });
setOfferCartQuantity('222', 1); setOfferCartQuantity('222', 2); setOfferCartQuantity('222', 3);
const optimistic = shown();
await wait(OFFER_CART_PAUSE + 80);
console.log(JSON.stringify({ before, loaded, html, optimistic, calls, after: shown(), folder: offerCartControl({ id: 'folder:9', title: 'Alle Mutti' }) }));
""")
        self.assertIn(" hidden", found["before"], "geen knoppen tot het mandje gelezen is")
        self.assertEqual(found["loaded"], [["111", False, "2", False], ["222", False, "0", True]])
        self.assertIn('value="2"', found["html"])
        self.assertNotIn(" hidden", found["html"])
        for marker in (
            'data-cart="111"',
            'data-cart-step="-1"',
            'data-cart-step="1"',
            'min="0"',
            "offers.cart.quantity",
            "list.qty_minus",
            "offers.cart.plus",
        ):
            self.assertIn(marker, found["html"], marker)
        self.assertEqual(found["optimistic"][1], ["222", False, "3", False], "het aantal staat er meteen")
        self.assertEqual(
            found["calls"],
            [
                {"url": "/api/ah/cart", "method": "GET", "body": None},
                {"url": "/api/ah/cart/items/222", "method": "PUT", "body": {"quantity": 3, "title": "Product 222"}},
            ],
            "drie keer plus is een verzoek met het exacte aantal",
        )
        self.assertEqual(found["after"], [["111", False, "2", False], ["222", False, "3", False]])
        self.assertEqual(found["folder"], "", "een folderactie voor een hele lijn is geen product")

    def test_2026_11_10_zero_removes_a_refusal_shows_the_error_and_an_unlinked_store_has_no_buttons(self):
        found = self.run_js("""
answers = [{ items: [{ id: '111', quantity: 2 }] }, new Error('Er staat een bestelling open'), { items: [{ id: '111', quantity: 2 }] }];
await loadOfferCart('ah');
setOfferCartQuantity('111', 0);
const emptied = shown()[0];
await wait(OFFER_CART_PAUSE + 80);
const reverted = shown()[0];
const sent = calls.map((call) => [call.method, call.url, call.body && call.body.quantity]);
setOfferCartQuantity('111', 250); const clamped = offerCartQuantity('111');
await loadOfferCart('picnic');
console.log(JSON.stringify({ emptied, reverted, sent, messages, clamped, picnic: shown(), available: ['ah', 'picnic', 'crisp', 'jumbo', 'lidl'].map(offerCartAvailable) }));
""")
        self.assertEqual(found["emptied"], ["111", False, "0", True], "op nul staat alleen de plus er nog")
        self.assertEqual(found["sent"], [["GET", "/api/ah/cart", None], ["PUT", "/api/ah/cart/items/111", 0], ["GET", "/api/ah/cart", None]])
        self.assertEqual(found["reverted"], ["111", False, "2", False], "na een weigering staat het aantal van de winkel er weer")
        self.assertEqual(found["messages"], ["Er staat een bestelling open"])
        self.assertEqual(found["clamped"], 99)
        self.assertEqual([box[1] for box in found["picnic"]], [True, True], "een winkel zonder koppeling: geen knoppen")
        self.assertEqual(found["available"], [True, False, True, False, False])


class PackFamiliesTest(PricesCase):
    """Melding van 2026-11-09: "rundergehakt van 300gr, 500gr of 1000gr hebben vaak losse prijzen waarbij de 300gr in de aanbieding
    is, dat maakt het nog niet goedkoper dan de bulk 1000gr verpakking"."""

    async def test_2026_11_09_packs_of_one_product_share_a_card_with_the_cheapest_per_unit(self):
        await prices.record(
            "ah",
            [{"id": "1000", "title": "AH Rundergehakt 1000 g", "price": 7.49, "unitSize": "1000 g", "brand": "AH"}],
            now="2026-11-08T08:00:00+00:00",
        )
        found = {
            item["id"]: item
            for item in await prices.annotate(
                "ah", [offer("300", "AH Rundergehakt 300 g", 3.65, 4.29, "nu 3,65", unitSize="300 g", brand="AH")], today="2026-11-09"
            )
        }
        family = found["300"]["family"]
        self.assertEqual([(p["productId"], p["cheapest"]) for p in family["packs"]], [("300", False), ("1000", True)])
        self.assertEqual(found["300"]["verdict"]["cheaperPack"]["productId"], "1000", "de 300 g in de aanbieding is per kilo duurder dan de 1000 g")


class ConditionalOfferPriceTest(PricesCase):
    """Melding van 2026-11-09 bij Mutti Pizzasaus aromatica (2e halve prijs): "ik zie 2x een lagere prijs afgelopen jaar ook al
    heb ik 'laagste prijs in een jaar' aangeklikt. er staat vandaag 2,49 euro in de grafiek". De kaart en het filter rekenden met
    wat een stuk bij de actie kost (1,87), de prijsgeschiedenis in de popup met de gewone prijs die AH bij zo'n actie als prijs
    noemt (2,49): als actieprijs van vandaag, als laagste actieprijs en als balk in de grafiek."""

    def mutti(self) -> dict:
        return {
            "id": "234871",
            "title": "Mutti Pizzasaus aromatica",
            "price": 2.49,
            "priceBefore": None,
            "promoLabel": "2e halve prijs",
            "unitSize": "388 ml",
            "brand": "Mutti",
        }

    async def test_2026_11_09_the_history_gives_what_a_piece_costs_with_the_offer(self):
        await self.sync_offer(f"{TODAY}T05:00:00+00:00", self.mutti())
        product = await self.product("234871")
        episode = product["episodes"][0]
        self.assertEqual((episode["price"], episode["perPiece"]), (2.49, 1.87), "de prijs van de winkel blijft, de stukprijs komt erbij")
        self.assertEqual((product["lowestPrice"], product["highestPrice"]), (1.87, 1.87), "de laagste actieprijs is de stukprijs")
        annotated = (await prices.annotate("ah", [self.mutti()], today=TODAY))[0]
        self.assertEqual(annotated["unitPrice"], episode["perPiece"], "de kaart en de prijsgeschiedenis noemen dezelfde prijs")

    async def test_2026_11_09_a_plain_discount_keeps_its_price(self):
        await self.sync_offer(f"{TODAY}T05:00:00+00:00", offer("1", "AH Penne", 0.89, 1.19, "25% korting"))
        product = await self.product("1")
        self.assertEqual((product["episodes"][0]["perPiece"], product["lowestPrice"]), (0.89, 0.89))

    @unittest.skipUnless(shutil.which("node"), "Node is not installed")
    def test_2026_11_09_the_chart_and_the_popup_show_the_price_per_piece(self):
        product = {
            "store": "ah",
            "productId": "234871",
            "title": "Mutti Pizzasaus aromatica",
            "unitSize": "388 ml",
            "onOfferNow": True,
            "episodes": [
                {
                    "start": days(0),
                    "end": days(6),
                    "open": False,
                    "price": 2.49,
                    "perPiece": 1.87,
                    "priceBefore": None,
                    "promoLabel": "2e halve prijs",
                }
            ],
            "timesOnOffer": 1,
            "lowestPrice": 1.87,
            "regularPrice": 2.49,
            "regular": [{"from": days(-300), "to": days(0), "price": 2.49}],
            "purchases": [{"date": days(-247), "price": 1.87, "quantity": 1, "source": "import", "ref": "1"}],
            "observed": [],
            "lineOffers": [],
        }
        shown = {"price": 2.49, "unitPrice": 1.87, "promoLabel": "2e halve prijs", "verdict": {"lowestRegular": 2.49}}
        html = test_history_chart_js.HistoryChartTest().render(product, offer=shown)
        bar = re.search(r'<g class="ohc-bar[^"]*"[^>]*><title>(.*?)</title><rect x="[\d.]+" y="([\d.]+)"', html["chart"])
        paid = re.search(r'class="ohc-paid".*?<circle cx="[\d.]+" cy="([\d.]+)"', html["chart"])
        head = re.search(r'<p class="ohc-head__price">(.*?)</p>', html["headOffer"])
        assert bar and paid and head, html
        self.assertIn("1,87", bar.group(1), "het hoverlabel noemt de stukprijs")
        self.assertNotIn("2,49", bar.group(1))
        # De balk van vandaag staat op de hoogte van de aankoop van 1,87: `y` is de bovenkant van de balk, `cy` het midden van het rondje.
        self.assertLess(abs(float(bar.group(2)) - float(paid.group(1))), 12, "de balk van vandaag staat op 1,87, niet op 2,49")
        self.assertRegex(html["detail"], r"<td>[^<]*1,87[^<]*</td><td>[^<]*2e halve prijs", "de tabel met periodes noemt de stukprijs")
        self.assertRegex(head.group(1), r"<b>[^<]*1,87</b> <s>[^<]*2,49</s>", "de kop van de popup toont de prijs zoals de kaart")


class RegularPriceFromEverySourceTest(PricesCase):
    """2026-11-12, gemeld: bij veel producten staat dat de app geen gewone prijs van dat product kent, terwijl er veel data is.
    Het oordeel keek alleen naar de laatste 30 dagen, dus een aankoop van een half jaar terug telde niet en de badge viel terug
    op de claim van de winkel (`store`)."""

    async def test_2026_11_12_an_imported_purchase_of_200_days_ago_is_a_known_regular_price(self) -> None:
        await self.sync_offer(f"{TODAY}T05:00:00+00:00", offer("1", "AH Pindakaas", 1.99, 2.99, "nu 1,99", validFrom=TODAY, validUntil=days(6)))
        with closing(db(price_import)) as conn, conn:
            conn.execute(
                "INSERT INTO imported_purchases (store, order_ref, position, day, title, quantity, paid, regular, imported_at) "
                "VALUES ('ah', 'M1', 1, ?, 'AH Pindakaas', 1, 2.79, 2.79, 'x')",
                (days(-200),),
            )
        # Sinds het antwoord van de eigenaar (eindreview 2026-11-12) telt een aankoop alleen met een bevestigde koppeling, niet op naam.
        await product_links.save("ah", "AH Pindakaas", {"productId": "1", "title": "AH Pindakaas"}, now=f"{TODAY}T00:00:00+00:00")
        annotated: dict = (await prices.annotate("ah", [offer("1", "AH Pindakaas", 1.99, 2.99, "nu 1,99")], today=TODAY))[0]
        self.assertNotEqual(annotated["badge"]["source"], "store", "de app kent een gewone prijs van dit product")
        self.assertEqual(annotated["badge"]["regular"], {"price": 2.79, "day": days(-200), "source": "import", "judged": True, "fresh": False})

    async def test_2026_11_12_an_import_linked_by_name_only_counts_once_you_link_it(self) -> None:
        """Uitspraak van de eigenaar bij de eindreview van 2026-11-12: alleen bevestigde koppelingen tellen in het oordeel. Een
        ingelezen aankoop die alleen op naam bij het product hoort (de mail noemt geen verpakking) staat in de prijsgeschiedenis,
        maar is geen bron voor het oordeel: de kaart houdt de badge van de winkel. Koppel je hem zelf, dan telt hij wel. Dit keert
        de melding hierboven om voor aankopen op naam, met opzet."""
        await self.sync_offer(f"{TODAY}T05:00:00+00:00", offer("1", "AH Pindakaas", 1.99, 2.99, "nu 1,99", validFrom=TODAY, validUntil=days(6)))
        with closing(db(price_import)) as conn, conn:
            conn.execute(
                "INSERT INTO imported_purchases (store, order_ref, position, day, title, quantity, paid, regular, imported_at) "
                "VALUES ('ah', 'M1', 1, ?, 'AH Pindakaas', 1, 2.79, 2.79, 'x')",
                (days(-200),),
            )
        annotated: dict = (await prices.annotate("ah", [offer("1", "AH Pindakaas", 1.99, 2.99, "nu 1,99")], today=TODAY))[0]
        self.assertEqual(annotated["badge"]["source"], "store", "op naam is geen bron voor het oordeel")
        purchases: list = (await self.product("1"))["purchases"]
        self.assertEqual([(p["date"], p["source"]) for p in purchases], [(days(-200), "import")], "wel in de prijsgeschiedenis")
        await product_links.save("ah", "AH Pindakaas", {"productId": "1", "title": "AH Pindakaas"}, now=f"{TODAY}T00:00:00+00:00")
        linked: dict = (await prices.annotate("ah", [offer("1", "AH Pindakaas", 1.99, 2.99, "nu 1,99")], today=TODAY))[0]
        self.assertEqual((linked["badge"]["source"], linked["badge"]["regular"]["source"]), ("dated", "import"))


class SpeedTest(PricesCase):
    """Meldingen over traagheid: het dure werk gebeurt een keer, niet bij elke aanvraag."""

    async def test_2026_11_08_offers_page_computes_the_verdict_once_per_etag(self):
        # "het laden van deze pagina duurt redelijk lang: /offers" (4.1.3): drie aanvragen bij het openen, elk het hele oordeel.
        await self.sync_offer(
            f"{TODAY}T05:00:00+00:00",
            offer("1", "AH Penne", 0.89, 1.19, "25% korting", unitSize="500 g"),
        )
        client = self.client_for(create_app())
        with mock.patch.object(prices, "annotate", side_effect=prices.annotate) as annotate:
            for _ in range(3):
                self.assertEqual((await client.get("/api/offers?store=ah")).status_code, 200)
        self.assertEqual(annotate.call_count, 1)

    async def test_2026_11_08_price_history_builds_the_catalogue_once(self):
        # "deze pagina is veel trager dan dat hij redelijkerwijs zou moeten zijn: /offers/history?..." (4.1.5).
        await prices.record("ah", [{"id": "1", "title": "AH Pindakaas", "price": 2.99}])
        client = self.client_for(create_app())
        with mock.patch.object(prices, "_known_products", wraps=prices._known_products) as built:
            for query in ("pindakaas", "pinda", "kaas"):
                self.assertEqual(
                    (
                        await client.get(
                            "/api/prices/history",
                            query_string={"store": "ah", "q": query},
                        )
                    ).status_code,
                    200,
                )
        self.assertEqual(built.call_count, 1)

    async def test_2026_11_08_the_verdict_reads_only_the_offered_products(self):
        # Het oordeel las de hele geschiedenis van de winkel (138.000 regels in productie), ook van producten zonder aanbieding.
        await self.sync_offer(
            "2026-01-05T05:00:00+00:00",
            offer(
                "2",
                "AH Hagelslag",
                1.49,
                1.99,
                "nu 1,49",
                validFrom="2026-01-05",
                validUntil="2026-01-11",
            ),
        )
        await self.sync_offer("2026-01-11T23:00:00+00:00")
        with mock.patch.object(prices, "_episode_effective", wraps=prices._episode_effective) as read:
            await prices.annotate("ah", [offer("1", "AH Penne", 0.89, 1.19, "25% korting")], today=TODAY)
        self.assertEqual(read.call_count, 0, "AH Hagelslag is niet in de aanbieding")


class ArchiveTest(unittest.TestCase):
    """Meldingen over het prijsarchief."""

    def test_2026_11_08_an_uncertain_archive_link_does_not_stretch_a_chart_to_2009(
        self,
    ):
        # "waarom begint die bij 2009 als daar geen data voor is?" (4.1.6): "AH Goudse oude kaas 48" uit 2009 hing op woorden
        # aan "AH Oude kaas L".
        row = {
            "store": "ah",
            "product_id": "579426",
            "title": "AH Oude kaas L",
            "source_title": "AH Goudse oude kaas 48",
            "brand": "AH",
            "unit_size": "400 g",
            "price": None,
            "price_before": None,
            "match_kind": "approximate",
            "description": "Van de versafdeling",
            "promo_label": "Folder | Van de versafdeling | koppeling onzeker: AH Oude kaas L",
            "url": "https://www.supermarktaanbiedingen.com/folders/albert_heijn/2009/26/ah-goudse-oude-kaas-48",
        }
        with closing(__import__("sqlite3").connect(":memory:")) as conn:
            kept = price_archive_tidy.Tidy(conn, keep_unlinked=True).offer(dict(row))
            dropped = price_archive_tidy.Tidy(conn, keep_unlinked=False).offer(dict(row))
        self.assertIsNone(dropped)
        assert kept is not None
        self.assertTrue(kept["product_id"].startswith("folder:"))
        self.assertEqual(kept["title"], "Folder: AH Goudse oude kaas 48")

    def test_2026_11_08_picnic_and_crisp_observations_are_prices(self):
        # De gists van Picnic en Crisp werden geweigerd als beschadigd archief (4.1.6).
        from mealieshopper import price_archive

        self.assertEqual(
            price_archive.site_document("picnic/observations/2022-001.json"),
            ("price", "picnic"),
        )
        self.assertEqual(price_archive.site_document("observations/2021-001.json"), ("price", None))


@unittest.skipUnless(shutil.which("node"), "Node is niet geïnstalleerd")
class BrowserTest(unittest.TestCase):
    """Meldingen over wat de pagina doet, met de echte router, tabknoppen en winkelkeuze in Node (zie test_history_stores_js)."""

    run_script = test_history_stores_js.HistoryStoreNavigationTest.run_script  # dezelfde nagebootste pagina, zonder die tests nog eens te draaien

    def test_2026_11_08_unlinked_store_stays_reachable_in_price_history(self):
        # 3.13.1 in productie, overgezet in 4.1.2: prijzen uit een archief van een winkel zonder koppeling waren onbereikbaar.
        result: dict = self.run_script("""
state.linkedStores = {};
routerApply('http://localhost/offers/history?store=crisp'); await settle();
console.log(JSON.stringify({store: offersState.store, requests}));
""")
        self.assertEqual(result["store"], "crisp")
        self.assertTrue(any("/api/prices/history?store=crisp&" in path for path in result["requests"]))

    def test_2026_11_08_offers_page_asks_once_for_the_right_week(self):
        # Drie aanvragen bij het openen van /offers (4.1.3): twee voor dezelfde week en een voor de week uit Mealie.
        result: dict = self.run_script("""
state.weekStartKnown = false; activePanel = 'offers';
showOffers(); showOffers(); await settle();
const before = requests.filter(path => path.startsWith('/api/offers?')).length;
weekStartSettled(); showOffers(); showOffers(); await settle();
console.log(JSON.stringify({before, after: requests.filter(path => path.startsWith('/api/offers?')).length}));
""")
        self.assertEqual(result, {"before": 0, "after": 1})

    def test_2026_11_08_link_with_a_product_sends_it_as_pin_from_the_first_request(
        self,
    ):
        # De link noemt het product op id (4.1.4); in 4.1.2 zette het adres dat pas na het eerste laden.
        result: dict = self.run_script("""
routerApply('http://localhost/offers/history?q=Dr.+Oetker&product=233387'); await settle();
console.log(JSON.stringify({requests: requests.filter(path => path.startsWith('/api/prices/history'))}));
""")
        self.assertTrue(result["requests"])
        self.assertTrue(all("pin=233387" in path for path in result["requests"]), result["requests"])


@unittest.skipUnless(shutil.which("node"), "Node is niet geïnstalleerd")
class StaleTabTest(unittest.TestCase):
    """2026-11-09: een tabblad van 6 november draaide na drie deploys nog de scripts van 3.13.1, en zocht dus op naam."""

    def test_the_asset_version_follows_the_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            static = Path(tmp)
            (static / "app.js").write_text("eerst")
            first = assets.asset_version(static)
            (static / "app.js").write_text("daarna")
            self.assertNotEqual(assets.asset_version(static), first)

    def test_healthz_tells_the_asset_version_and_the_page_carries_it(self):
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_ASSET_VERSION": "abc123"}):
            app = create_app()
        self.assertEqual(app.config["ASSET_VERSION"], "abc123")
        template = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn(
            '<meta name="ms-asset-version" content="{{ config.ASSET_VERSION }}">',
            template,
        )
        app_py = (ROOT / "mealieshopper" / "app.py").read_text(encoding="utf-8")
        self.assertIn('"assetVersion": app.config["ASSET_VERSION"]', app_py)

    def test_a_stale_tab_loads_the_whole_page_on_the_next_click(self):
        router = (ROOT / "static" / "router.js").read_text(encoding="utf-8")
        block = router[router.index("// ---- een tabblad van voor een nieuwe versie") :]
        navigate = router[router.index("function routerNavigate(href) {") : router.index("// Een winkel die in het adres staat")]
        script = (
            r"""
const document = {querySelector: () => ({content: "oud"}), addEventListener: () => {}, visibilityState: "visible"};
const assigned = []; const applied = [];
const window = {location: {origin: "http://localhost", pathname: "/offers", search: "", assign: (href) => assigned.push(href)},
  addEventListener: () => {}};
const history = {pushState: () => {}};
function routerRememberScroll() {}
function routerApply(href) { applied.push(href); }
function setInterval() {}
"""
            + block
            + navigate
            + r"""
routerNavigate("/offers/history?product=1");
routerAssets.server = "nieuw";
routerNavigate("/offers/history?product=2");
console.log(JSON.stringify({assigned, applied}));
"""
        )
        result = subprocess.run(["node", "-e", script], check=False, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {
                "assigned": ["/offers/history?product=2"],
                "applied": ["http://localhost/offers/history?product=1"],
            },
        )


class CookingIngredientsFitOnAPhoneTest(unittest.TestCase):
    """2026-11-10, issue #309: "zorg dat de huidige lijst met ingredienten ook leesbaar is op mobiele schermen (hij valt nu half
    buiten beeld)". Eén regel met een lang woord (een link, een lange samenstelling) maakte de kolom van de kookweergave breder
    dan het venster, en daarmee de hele lijst: op een telefoon viel de rechterhelft weg, ook in het receptvenster van het weekmenu."""

    CSS = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")

    def rule(self, selector: str) -> str:
        found = re.search(rf"^{re.escape(selector)} \{{(.*?)\}}", self.CSS, re.S | re.M)
        assert found, selector
        return found.group(1)

    def test_the_column_never_gets_wider_than_the_window(self) -> None:
        self.assertIn("grid-template-columns: minmax(0, 1fr)", self.rule(".cook__columns"))

    def test_long_words_wrap_anywhere(self) -> None:
        for selector in (".cook-ingredient__text", ".cook .cook-step__text", ".cook-mode .cook-mode__text"):
            with self.subTest(selector):
                self.assertIn("overflow-wrap: anywhere", self.rule(selector), "break-word laat de minimale breedte van de kolom staan")

    def test_a_long_step_scrolls_from_the_top(self) -> None:
        # Met justify-content: center viel de bovenkant van een lange stap (met zijn ingrediënten en timers) buiten de scroll.
        stage = self.rule(".cook-mode__stage")
        self.assertNotIn("justify-content: center", stage)
        self.assertIn("overflow-y: auto", stage)
        self.assertIn("margin-top: auto", self.rule(".cook-mode__stage > :first-child"))


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class PriceHistoryChartHasRoomTest(unittest.TestCase):
    """2026-11-13: "Het aanbiedingenscherm met de grafiek en de historie is te klein om de grafiek mooi weer te geven. Zorg dat het
    vlak waar ook de grafiek zichtbaar is wat meer ruimte krijgt." Op een breed scherm kreeg het product met de grafiek alleen de
    hoogte tot de onderkant van de pagina; boven de lijst staan de zoekbalk, de schakelaar, de filters en de telling, dus bleef er
    op een scherm van 1080 px zo'n 360 px over en stond de grafiek half buiten beeld."""

    APP: str = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    HISTORY: str = (ROOT / "static" / "offers_history.js").read_text(encoding="utf-8")

    def fitted(self, *, viewport: int, wide: bool = True) -> str:
        """De maximale hoogte die offerHistoryFitList aan de lijst geeft, met de echte pageFitHeight en een nagebootst venster: de
        kolommen beginnen op 900 px, zijn 500 px hoog en de pagina loopt 50 px verder (de marge onder het vak)."""
        fit_start: int = self.APP.index("function pageFitHeight(")
        fit: str = self.APP[fit_start : self.APP.index("\n}\n", fit_start) + 3]
        part_start: int = self.HISTORY.index("const OFFER_HISTORY_MIN_HEIGHT")
        part: str = self.HISTORY[part_start : self.HISTORY.index("async function loadOfferHistory")]
        script: str = f"""
const detail = {{ style: {{}} }};
const $ = () => detail;
const window = {{ innerHeight: {viewport}, scrollY: 0, matchMedia: () => ({{ matches: {json.dumps(wide)} }}) }};
const document = {{ querySelector: () => ({{ getBoundingClientRect: () => ({{ bottom: 1450 }}) }}) }};
{fit}
{part}
const list = {{ style: {{}}, parentElement: {{ offsetParent: {{}}, getBoundingClientRect: () => ({{ top: 900, bottom: 1400 }}) }} }};
offerHistoryFitList(list);
console.log(JSON.stringify([list.style.maxHeight, detail.style.maxHeight]));
"""
        result: subprocess.CompletedProcess = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        lists: list[str] = json.loads(result.stdout)
        self.assertEqual(lists[0], lists[1], "de lijst en het product krijgen dezelfde hoogte")
        return lists[0]

    def test_a_low_screen_still_gives_the_chart_its_room(self) -> None:
        self.assertEqual(self.fitted(viewport=1080), "640px", "eerst bleef hier 240 px of minder van over")

    def test_a_tall_screen_still_fits_exactly(self) -> None:
        self.assertEqual(self.fitted(viewport=2000), "1050px", "op een hoog scherm blijft het vak tot de onderkant van de pagina lopen")

    def test_a_narrow_screen_keeps_the_page_scroll(self) -> None:
        self.assertEqual(self.fitted(viewport=1080, wide=False), "", "op een smal scherm geldt het maximum uit styles.css")


@unittest.skipUnless(shutil.which("node"), "Node is not installed")
class PurchaseBoxesHaveRoomTest(unittest.TestCase):
    """2026-11-13: "Voer een vergelijkbare verbetering door voor het bestellingen/kassabon scherm, dat is ook veel te klein." Op een
    breed scherm kregen de tabel met aankopen, de kaarten, het overzicht en het vak met de producten of de bon van een geopende
    aankoop alleen de hoogte tot de onderkant van de pagina, en pageFitHeight gaf niet minder dan 240 px. Boven de tabel staan de
    kop, de uitleg, de zoekbalk, de filters, een melding en de weergavebalk, dus op een laptop was elk vak 240 px: zo'n drie rijen."""

    APP: str = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    ORDERS: str = (ROOT / "static" / "orders.js").read_text(encoding="utf-8")
    VIEWS: str = (ROOT / "static" / "purchase_views.js").read_text(encoding="utf-8")

    def fitted(self, *, viewport: int, wide: bool = True) -> dict[str, str]:
        """De maximale hoogte die elk vak krijgt, met de echte pageFitHeight, fitPurchaseTable, fitReceiptBox en purchaseViewFit en
        een nagebootst venster: de vakken beginnen op 900 px, zijn 500 px hoog en de pagina loopt 50 px verder (de marge eronder)."""
        fit_start: int = self.APP.index("function pageFitHeight(")
        fit: str = self.APP[fit_start : self.APP.index("\n}\n", fit_start) + 3]
        orders_start: int = self.ORDERS.index("const PURCHASE_MIN_HEIGHT")
        orders: str = self.ORDERS[orders_start : self.ORDERS.index('window.addEventListener("resize"', orders_start)]
        views_start: int = self.VIEWS.index("function purchaseViewFit()")
        views: str = self.VIEWS[views_start : self.VIEWS.index("\n}\n", views_start) + 3]
        script: str = f"""
const box = () => ({{ hidden: false, style: {{}}, offsetParent: {{}}, classList: {{ toggle() {{}} }}, getBoundingClientRect: () => ({{ top: 900, bottom: 1400 }}) }});
const els = {{
  "#ah-purchase-table-wrap": box(),
  "#ah-order-items": box(),
  "#ah-order-detail": {{ hidden: false }},
  "#ah-purchase-cards": box(),
  "#ah-purchase-overview": Object.assign(box(), {{ hidden: true }}),
}};
const $ = (selector) => els[selector];
const orderPage = {{ purchase: {{}} }};
const window = {{ innerHeight: {viewport}, scrollY: 0, matchMedia: () => ({{ matches: {json.dumps(wide)} }}) }};
const document = {{ querySelector: () => ({{ getBoundingClientRect: () => ({{ bottom: 1450 }}) }}) }};
{fit}
{orders}
{views}
fitPurchaseTable();
fitReceiptBox();
purchaseViewFit();
console.log(JSON.stringify(Object.fromEntries(Object.entries(els).map(([id, el]) => [id, el.style ? (el.style.maxHeight ?? "") : null]))));
"""
        result: subprocess.CompletedProcess = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    def test_a_laptop_screen_gives_every_box_its_room(self) -> None:
        heights: dict[str, str] = self.fitted(viewport=1080)
        for box in ("#ah-purchase-table-wrap", "#ah-order-items", "#ah-purchase-cards"):
            self.assertEqual(heights[box], "640px", f"{box}: eerst bleef hier 240 px van over")
        self.assertEqual(heights["#ah-purchase-overview"], "", "een vak dat dicht is, blijft ongemoeid")

    def test_a_tall_screen_still_fits_exactly(self) -> None:
        heights: dict[str, str] = self.fitted(viewport=2000)
        for box in ("#ah-purchase-table-wrap", "#ah-order-items", "#ah-purchase-cards"):
            self.assertEqual(heights[box], "1050px", f"{box}: op een hoog scherm loopt het vak tot de onderkant van de pagina")

    def test_a_narrow_screen_keeps_the_page_scroll(self) -> None:
        heights: dict[str, str] = self.fitted(viewport=1080, wide=False)
        for box in ("#ah-purchase-table-wrap", "#ah-order-items", "#ah-purchase-cards"):
            self.assertEqual(heights[box], "", f"{box}: op een smal scherm scrolt de pagina")


class ScrollListsAreUniformTest(unittest.TestCase):
    """2026-11-13, na de melding dat het scherm Bestellingen en kassabonnen veel te klein was en de vraag welke vakken nog meer zo
    smal waren: "Je mag ze allemaal wel gelijktrekken, dan ziet het er allemaal uniform uit." De lijsten met een eigen schuifbalk
    hadden elk een eigen maat (220, 230, 300, 320 en 420 px, 40, 50 en 60% van het scherm); nu delen ze één maximum."""

    CSS: str = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
    ORDERS: str = (ROOT / "static" / "orders.js").read_text(encoding="utf-8")
    HISTORY: str = (ROOT / "static" / "offers_history.js").read_text(encoding="utf-8")
    LISTS: tuple[str, ...] = (
        ".plan-recipe-results",  # de receptkiezer in het plandialoog
        ".link-list",  # het koppeldialoog
        ".audit-body",  # het verzoek en het antwoord in het logboek
        ".ohc-list",  # de lijst in de prijsgeschiedenis op een smal scherm
        ".offer-facet--scroll",  # de lijsten met merken, categorieën en tags in de filters
        ".compare-list",  # verpakkingen vergelijken
        ".import-prompt pre",  # de opdracht bij het importeren van oude aankopen
        ".import-report",  # het rapport van dat importeren en van het bulk-importeren van recepten
    )

    def rule(self, selector: str) -> str:
        found: re.Match[str] | None = re.search(rf"^{re.escape(selector)} \{{(.*?)\n\}}", self.CSS, re.S | re.M)
        self.assertIsNotNone(found, f"regel {selector} niet gevonden")
        assert found is not None
        return found.group(1)

    def test_every_list_with_its_own_scrollbar_uses_the_one_maximum(self) -> None:
        for selector in self.LISTS:
            self.assertIn("max-height: var(--scroll-list-max);", self.rule(selector), selector)

    def test_the_maximum_is_640_px_but_never_more_than_60_percent_of_the_screen(self) -> None:
        self.assertIn("--scroll-list-max: min(640px, 60vh);", self.CSS)

    def test_the_boxes_that_fit_the_page_get_the_same_640_px(self) -> None:
        self.assertIn("const PURCHASE_MIN_HEIGHT = 640;", self.ORDERS)
        self.assertIn("const OFFER_HISTORY_MIN_HEIGHT = 640;", self.HISTORY)

    def test_no_other_list_gets_a_size_of_its_own_again(self) -> None:
        # Alleen het onderpaneel van de kookmodus (65%) en de productfoto in het groot (max(160px, ...), een foto en geen lijst) houden
        # een eigen verhouding tot het scherm; elke andere vaste hoogte hoort bij het token.
        fixed: list[str] = re.findall(r"^\s*max-height: (?!calc\(|none|var\(--scroll-list-max\))([^;]+);", self.CSS, re.M)
        self.assertEqual(
            fixed,
            ["max(160px, calc(100vh - 220px))", "max(160px, calc(100dvh - 220px))", "65%"],
            "gebruik var(--scroll-list-max) voor een lijst met een eigen schuifbalk",
        )


class LooseNamesSharedListTest(test_shared_links.SharedListCase):
    async def test_2026_11_10_a_loose_name_in_the_shared_list_counts_for_its_product(self):
        """Rick, 2026-11-10: "hoe lossen we dit probleem fatsoenlijk op voor de rest van de aankoopregels? kijk of er een patroon
        is en of we dit goed automatisch kunnen regelen". Een oude naam uit een bestelmail die in het gedeelde bestand staat, hoort
        bij het product van nu."""
        await self.seed_catalogue()
        orders = (
            test_price_import.mail_order(number=f"N{n}", day=f"2026-09-1{n}", items=test_shared_links.mail_lines("AH Doosjevol kersen"))
            for n in range(3)
        )
        await self.run_import(*orders)
        products = (await prices.history("ah", "", 50, today="2026-10-20", product="1234"))["products"]
        self.assertEqual(sum(p["timesBought"] for p in products if p["productId"] == "1234"), 1, "zonder het bestand is het een losse naam")
        prices._CATALOGUES.clear()  # het bestand verandert alleen met een update van de app, dus na een herstart van het proces
        with test_shared_links.shared(test_shared_links.CHERRIES):
            product = (await prices.history("ah", "", 50, today="2026-10-20", product="1234"))["products"][0]
        self.assertEqual((product["productId"], product["timesBought"]), ("1234", 4))
        self.assertEqual(sum(1 for p in product["purchases"] if p["source"] == "import"), 3)


class RemovedExactLinkTest(test_loose_names.LooseNamesCase):
    async def test_2026_11_11_a_removed_exact_link_stays_removed(self) -> None:
        """Eindreview van 2026-11-11: "An exact link that the user removes leaves the name in limbo, and the round makes the same
        link again". Na Ontkoppelen is de naam een kaart, een latere ronde koppelt hem niet opnieuw en Koppel op die kaart werkt."""
        name: str = "Jumbo Pindakaas naturel"
        self.bought(name, 2)
        search = test_loose_names.FakeSearch({name: [test_loose_names.item("1", "Jumbo Pindakaas Naturel", "350 g")]})
        self.assertEqual((await loose_names.run_round("jumbo", test_loose_names.NOW, search=search))["exact"], 1)
        self.assertEqual([link["origin"] for link in (await product_links.list_links("jumbo"))["links"]], ["exact"])
        self.assertTrue(await product_links.remove("jumbo", "name", product_links.fold(name)))
        cards: list[dict] = (await loose_names.page("jumbo"))["cards"]
        self.assertEqual([(card["name"], [c["productId"] for c in card["candidates"]]) for card in cards], [(name, ["1"])])
        again: dict = await loose_names.run_round("jumbo", test_loose_names.later(days=91), search=search)
        self.assertEqual((again["searches"], again["exact"], again["candidates"]), (1, 0, 1), "opgezocht, niet opnieuw gekoppeld")
        self.assertEqual((await product_links.list_links("jumbo"))["links"], [])
        self.assertEqual(self.row("jumbo", name)["outcome"], "candidates")
        third: dict = await loose_names.run_round("jumbo", test_loose_names.later(days=182), search=search)
        self.assertEqual((third["searches"], third["exact"], third["candidates"]), (1, 0, 1), "ook een ronde later niet")
        self.assertEqual((await product_links.list_links("jumbo"))["links"], [])
        link: dict = await loose_names.confirm("jumbo", cards[0]["key"], "1")
        self.assertEqual((link["productId"], link["origin"]), ("1", "confirmed"))
        self.assertEqual((await loose_names.page("jumbo"))["cards"], [])


class SameDealAFewCentsApartTest(unittest.TestCase):
    """2026-11-11: "dit lijkt me een afrondingsfout, dat mag genegeerd worden", bij drie broden van AH met 1+1 gratis voor 1,20
    per stuk en het label "0,03 boven de laagste van het jaar (aug)". In augustus was het dezelfde actie: de folder gaf geen
    prijs, dus de app rekende met de gewone prijs van de weken eromheen (2,34: 1,17 per stuk), nu met 2,39 (1,195). Een verschil
    van een paar cent tussen twee berekende prijzen is geen duurdere aanbieding."""

    TODAY = "2026-11-11"
    POINTS = [("2020-01-06", 2.2, "offer"), ("2026-08-31", 1.17, "line"), ("2026-09-28", 1.75, "line"), ("2026-11-10", 2.39, "purchase")]

    def test_the_same_deal_a_few_cents_higher_is_the_lowest_of_the_year(self) -> None:
        for effective in (1.195, 1.2):
            with self.subTest(effective):
                found = offer_ranking.year_low(effective, self.POINTS, self.TODAY)
                self.assertEqual((found["status"], found["above"], found["price"], found["month"]), ("lowest", 0.0, 1.17, "2026-08"))

    def test_a_real_difference_still_counts(self) -> None:
        found = offer_ranking.year_low(1.25, self.POINTS, self.TODAY)
        self.assertEqual((found["status"], found["above"]), ("above", 0.08))

    def test_the_margin_is_a_few_cents_at_most(self) -> None:
        # 3 procent van 10 euro is 30 cent, en dat is geen afronding meer: de marge houdt op bij 5 cent.
        points = [("2020-01-06", 12.0, "offer"), ("2026-08-31", 10.0, "offer")]
        self.assertEqual(offer_ranking.year_low(10.05, points, self.TODAY)["status"], "lowest")
        self.assertEqual(offer_ranking.year_low(10.06, points, self.TODAY)["status"], "above")
        cheap = [("2020-01-06", 0.5, "offer"), ("2026-08-31", 0.39, "offer")]
        self.assertEqual(offer_ranking.year_low(0.4, cheap, self.TODAY)["status"], "lowest")
        self.assertEqual(offer_ranking.year_low(0.42, cheap, self.TODAY)["status"], "above")


class CompressedResponsesTest(AppTestCase):
    """2026-11-12: "ik open net deze pagina, en het laden duurt lang, kan dat sneller?", bij /offers. De pagina haalde 5,3 MB op:
    3,7 MB voor de lijst van AH (2801 aanbiedingen), 1,2 MB aan scripts en 0,3 MB aan stijlen, allemaal onverpakt. De reverse
    proxy verpakte alleen de HTML. De app verpakt tekst nu zelf met gzip (compression.py): de lijst is dan 254 KB."""

    GZIP: ClassVar[dict[str, str]] = {"Accept-Encoding": "gzip, deflate, br"}

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"PASSKEY_AUTH_ENABLED": "false"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.client_for(create_app())

    async def test_2026_11_12_scripts_and_styles_are_sent_compressed(self) -> None:
        for name in ("app.js", "styles.css"):
            with self.subTest(name):
                plain: bytes = (ROOT / "static" / name).read_bytes()
                response = await self.client.get(f"/static/{name}?v=1", headers=self.GZIP)
                body: bytes = response.get_data()
                self.assertEqual((response.status_code, response.headers.get("Content-Encoding")), (200, "gzip"))
                self.assertIn("Accept-Encoding", response.headers.get("Vary", ""))
                self.assertEqual(int(response.headers["Content-Length"]), len(body))
                self.assertLess(len(body), len(plain) / 3)
                self.assertEqual(gzip.decompress(body), plain)

    async def test_2026_11_12_the_offers_are_sent_compressed_and_keep_their_etag(self) -> None:
        fetched: list[dict] = [
            {"id": str(n), "title": f"AH Kipfilet {n}", "price": 3.0, "priceBefore": 4.0, "promoLabel": "Bonus"} for n in range(60)
        ]
        with mock.patch.dict(offers.FETCHERS, {"ah": lambda: returned(fetched)}):
            await self.client.post("/api/offers/sync", json={"store": "ah"})
        plain = await self.client.get("/api/offers?store=ah")
        packed = await self.client.get("/api/offers?store=ah", headers=self.GZIP)
        self.assertEqual((plain.headers.get("Content-Encoding"), packed.headers.get("Content-Encoding")), (None, "gzip"))
        self.assertEqual(gzip.decompress(packed.get_data()), plain.get_data())
        self.assertEqual(packed.headers["ETag"], plain.headers["ETag"], "de browser vraagt met dezelfde ETag na of de lijst veranderd is")
        again = await self.client.get("/api/offers?store=ah", headers={**self.GZIP, "If-None-Match": packed.headers["ETag"]})
        self.assertEqual((again.status_code, again.get_data()), (304, b""))
        # Een tweede keer komt het verpakte antwoord uit het geheugen (dezelfde ETag): dezelfde bytes.
        self.assertEqual((await self.client.get("/api/offers?store=ah", headers=self.GZIP)).get_data(), packed.get_data())

    async def test_2026_11_12_what_does_not_gain_from_it_stays_as_it_is(self) -> None:
        cases: dict[str, tuple[str, dict[str, str]]] = {
            "de browser vraagt er niet om": ("/static/app.js", {}),
            "de browser wijst gzip af": ("/static/app.js", {"Accept-Encoding": "gzip;q=0, identity"}),
            "een deel van een bestand": ("/static/app.js", {**self.GZIP, "Range": "bytes=0-99"}),
            "een plaatje is al verpakt": ("/favicon.ico", self.GZIP),
            "een kort antwoord": ("/api/offers/status", self.GZIP),
        }
        for reason, (path, headers) in cases.items():
            with self.subTest(reason):
                response = await self.client.get(path, headers=headers)
                self.assertIn(response.status_code, (200, 206))
                self.assertIsNone(response.headers.get("Content-Encoding"))


if __name__ == "__main__":
    unittest.main()


class BoughtProductHasPriceHistoryTest(test_ah_price_index.RoundCase):
    """Melding (2026-11-13), bij een schermfoto van vier broden van AH op /offers, drie met een gestippelde badge: "heel veel
    prijzen hebben geen "vaste" historie, ik zie de stippellijntjes. [...] ieder product wat eerder gekocht is moet een fatsoenlijke
    prijs historie hebben".

    De gestippelde badge betekent dat de app geen gewone prijs van het laatste jaar kent en dus de van-prijs van de winkel toont.
    De app kende de gewone prijs alleen van de dagen waarop ze het product zelf zag. Nu haalt een ronde de prijs per week van
    ahprijsindex.nl voor elk product dat je kocht (`ah_price_index.py`)."""

    BREAD: ClassVar[dict] = {"id": "446406", "title": "AH Les pains boulogne heel", "brand": "AH", "unitSize": "per stuk"}

    async def badge(self) -> dict:
        bread: dict = {
            **self.BREAD,
            "price": 2.39,
            "priceBefore": 2.39,
            "promoLabel": "1+1 gratis",
            **deals.describe("1+1 gratis", price_now=2.39, price_before=2.39),
        }
        return (await prices.annotate("ah", [bread], today=test_ah_price_index.TODAY))[0]["badge"]

    async def test_a_bread_bought_long_ago_gets_a_solid_badge_after_the_round(self) -> None:
        await self.buy(446406, day="2025-06-02")  # langer dan een jaar geleden: te oud voor een oordeel
        self.assertEqual((await self.badge())["source"], "store", "zonder de index: de gestippelde badge")
        with served(test_ah_price_index.html(test_ah_price_index.FIXTURE.read_text(encoding="utf-8"))):
            result = await ah_price_index.run_round(now=test_ah_price_index.NOW)
        self.assertEqual((result["checked"], result["prices"]), (1, 225))
        badge: dict = await self.badge()
        self.assertEqual((badge["source"], badge["percent"]), ("history", 50))
        self.assertEqual(badge["regular"]["price"], 2.39)

    async def test_the_price_history_goes_back_to_2022(self) -> None:
        await self.buy(446406)
        with served(test_ah_price_index.html(test_ah_price_index.FIXTURE.read_text(encoding="utf-8"))):
            await ah_price_index.run_round(now=test_ah_price_index.NOW)
        product: dict = (await prices.history("ah", "", 50, today=test_ah_price_index.TODAY, bought=True, product="446406"))["products"][0]
        self.assertEqual(product["regular"][0]["from"], "2022-07-25")
        self.assertEqual([segment["price"] for segment in product["regular"]], [2.39, 2.49, 2.59, 2.75, 2.79, 1.99, 2.19, 2.29, 2.49, 2.39])


class SlowOffersPagesTest(AppTestCase):
    """Melding (2026-11-13): "kijk wat er mis is met de performance van https://shopper.ytm.nl/offers en de links daaronder. het
    duurt regelmatig heel lang (e.g. 10s ofzo?) voor die pagina geladen is."

    Gemeten in productie met `MEALIESHOPPER_TELEMETRY`, na de ronde langs de prijsindex (309.000 prijzen van AH) en met een
    prijsarchief (146.000 rijen in `offer_history`):

    - `/api/offers/history` las alle rijen en zette ze op de event loop om: 6,5 seconden, waarvan de hele app er 5 stilstond.
    - `/api/offers` telde voor de ETag bij elke aanvraag alle prijzen van de winkel: 1,6 seconde, ook voor een 304.
    - `/api/prices/history` zocht de prijzen van vijftig producten via de index op dag: 1,6 seconde.
    - De database stond niet in WAL: een schrijver hield de lezers tegen, tot `database is locked`."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"MEALIESHOPPER_DATA_DIR": tmp.name, "PASSKEY_AUTH_ENABLED": "false"})
        patcher.start()
        self.addCleanup(patcher.stop)
        run(auth.init_db())

    def fill_history(self, products: int) -> None:
        """`products` producten per winkel bij AH en Jumbo, elk met drie periodes, waarvan de middelste een voortzetting is."""
        rows: list[tuple] = []
        for store in ("ah", "jumbo"):
            for number in range(products):
                for period in range(3):
                    day: int = 1 + (number * 7 + period * 5) % 27
                    month: str = f"2026-{period + 1:02d}"
                    rows.append(
                        (
                            store,
                            f"p{number:04d}",
                            f"{'Kaas' if number % 3 else 'Brood'} {number}",
                            1.0 + period,
                            f"{month}-{day:02d}T05:00:00+00:00",
                            f"{month}-{min(28, day + number % 4):02d}T05:00:00+00:00",
                            None if period == 2 and number % 5 == 0 else "2026-06-01T05:00:00+00:00",
                            period % 2,
                        )
                    )
        with closing(db(offers)) as conn, conn:
            conn.executemany(
                "INSERT INTO offer_history (store, product_id, title, price, first_seen, last_seen, ended_at, continued) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )

    async def history_the_old_way(self, store: str | None, query: str, limit: int) -> dict:
        """Zoals tot 4.25.1: alle rijen lezen, per product samenvoegen, sorteren en afkappen."""
        stores: list[str] = [store] if store else list(offers.STORES)
        async with offers._connect() as conn:
            rows = await conn.execute_fetchall(
                f"SELECT * FROM offer_history WHERE store IN ({','.join('?' * len(stores))}) AND title LIKE ? ORDER BY store, product_id, first_seen, id",
                (*stores, f"%{query}%"),
            )
        ranked: list[dict] = sorted(offers._history_products(rows).values(), key=lambda p: (p["lastSeen"], p["timesOnOffer"]), reverse=True)
        return {"products": ranked[:limit], "total": len(ranked)}

    async def test_2026_11_13_the_offer_history_reads_only_the_products_on_the_page(self) -> None:
        self.fill_history(120)
        with mock.patch.object(offers, "_history_products", wraps=offers._history_products) as merged:
            found: dict = await offers.history(limit=20)
        self.assertEqual(found["total"], 240)
        self.assertEqual(len(found["products"]), 20)
        self.assertEqual(len(list(merged.call_args.args[0])), 20 * 3, "alleen de rijen van de twintig producten, niet alle 720")

    async def test_2026_11_13_the_offer_history_is_the_same_as_before(self) -> None:
        self.fill_history(120)
        cases: tuple[tuple[str | None, str, int], ...] = (
            (None, "", 50),
            ("ah", "", 200),
            (None, "Brood", 30),
            ("jumbo", "Kaas 1", 10),
            (None, "bestaat niet", 50),
            (None, "", 1),
        )
        for store, query, limit in cases:
            with self.subTest(store=store, query=query, limit=limit):
                self.assertEqual(await offers.history(store, query, limit), await self.history_the_old_way(store, query, limit))

    async def test_2026_11_13_the_price_signature_does_not_count_the_prices(self) -> None:
        with mock.patch.object(prices, "_now", return_value="2026-11-13T12:00:00+00:00"):
            before: str = await prices.offers_signature("ah")
            self.assertFalse(before.startswith("fout:"), before)
            with closing(db(prices)) as conn, conn:
                conn.execute(
                    "INSERT INTO price_observations (store, product_id, day, source, title, price, seen_at) "
                    "VALUES ('ah', '1', '2026-11-13', 'search', 'Brood', 1.99, 'nu')"
                )
            after: str = await prices.offers_signature("ah")
            self.assertNotEqual(after, before, "een nieuw product ververst het oordeel bij de aanbiedingen")
            with closing(db(prices)) as conn, conn:  # dezelfde naam, een dag eerder: een prijs van een bekend product
                conn.execute(
                    "INSERT INTO price_observations (store, product_id, day, source, title, price, seen_at) "
                    "VALUES ('ah', '1', '2026-11-12', 'search', 'Brood', 1.89, 'nu')"
                )
            self.assertEqual(await prices.offers_signature("ah"), after, "de handtekening telt niet alle prijzen van de winkel")

    async def penne_on_offer(self) -> None:
        """AH Penne in de aanbieding (0,89, van 1,19), en een gewone prijs van tien dagen terug."""
        items: list[dict] = [offer("1", "AH Penne", 0.89, 1.19, "25% korting", unitSize="500 g")]
        with mock.patch.dict(offers.FETCHERS, {"ah": lambda: returned(items)}):
            await offers.sync("ah")
        await self.price("1", "AH Penne", 1.19, days_ago=10)
        await self.price("7", "AH Fusilli", 1.29, days_ago=10)  # gekocht, maar niet in de lijst

    async def price(self, product_id: str, title: str, price: float, days_ago: int, size: str = "500 g") -> None:
        day: str = (date.today() - timedelta(days=days_ago)).isoformat()
        await prices.record("ah", [{"id": product_id, "title": title, "price": price, "unitSize": size, "brand": "AH"}], now=f"{day}T08:00:00+00:00")

    async def test_2026_11_13_a_price_outside_the_list_keeps_the_offers_warm(self) -> None:
        """Melding (2026-11-13): "kijk wat er mis is met de performance van https://shopper.ytm.nl/offers". De ronde langs de
        prijsindex bewaart elke tien seconden een prijs, en elke prijs maakte de catalogus van elke winkel en de lijst koud."""
        await self.penne_on_offer()
        client: AppClient = self.client_for(create_app())
        first: ReadResponse = await client.get("/api/offers?store=ah")
        self.assertEqual(first.status_code, 200)
        await self.price("7", "AH Fusilli", 1.19, days_ago=3)  # een prijs voor een bekend product buiten de lijst
        with mock.patch.object(prices, "annotate", wraps=prices.annotate) as judged:
            again: ReadResponse = await client.get("/api/offers?store=ah", headers={"If-None-Match": first.headers["ETag"]})
            self.assertEqual(again.status_code, 304, "de lijst is niet veranderd")
            self.assertEqual((await client.get("/api/offers?store=ah")).status_code, 200)
            self.assertEqual(judged.call_count, 0, "de lijst uit de cache, zonder het oordeel opnieuw uit te rekenen")

    async def test_2026_11_13_a_price_inside_the_list_gives_a_new_verdict(self) -> None:
        """Melding (2026-11-13), zie hierboven: een prijs van een product in de lijst moet het oordeel wel verversen."""
        await self.penne_on_offer()
        client: AppClient = self.client_for(create_app())
        first: ReadResponse = await client.get("/api/offers?store=ah")
        self.assertEqual(first.get_json()["offers"][0]["verdict"]["regular"]["price"], 1.19)
        await self.price("1", "AH Penne", 0.95, days_ago=1)  # een lagere gewone prijs, dezelfde naam: alleen `prices` gaat omhoog
        again: ReadResponse = await client.get("/api/offers?store=ah", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(again.status_code, 200)
        verdict: dict = again.get_json()["offers"][0]["verdict"]
        self.assertEqual((verdict["regular"]["price"], verdict["kind"]), (0.95, "small"))

    async def test_2026_11_13_a_price_of_another_pack_gives_a_new_cheaper_pack(self) -> None:
        """Melding (2026-11-13): "kijk wat er mis is met de performance van https://shopper.ytm.nl/offers en de links daaronder. het
        duurt regelmatig heel lang (e.g. 10s ofzo?) voor die pagina geladen is." Sinds de fix telt de ETag alleen de prijzen die het
        antwoord raken. Een andere verpakking van een aanbieding hoort daarbij, ook buiten de lijst: haar prijs beslist over
        `cheaperPack` (review van taak 9)."""
        await self.penne_on_offer()  # 500 g voor 0,89: 1,78 per kilo
        await self.price("8", "AH Penne", 2.50, days_ago=10, size="1000 g")
        client: AppClient = self.client_for(create_app())
        first: ReadResponse = await client.get("/api/offers?store=ah")
        self.assertIsNone(first.get_json()["offers"][0]["verdict"]["cheaperPack"])
        await self.price("8", "AH Penne", 1.40, days_ago=2, size="1000 g")  # dezelfde naam en verpakking: alleen `prices` gaat omhoog
        again: ReadResponse = await client.get("/api/offers?store=ah", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(again.status_code, 200)
        cheaper: dict = again.get_json()["offers"][0]["verdict"]["cheaperPack"]
        self.assertEqual((cheaper["productId"], cheaper["price"]), ("8", 1.40))

    async def test_2026_11_13_a_price_of_a_namesake_moves_the_receipt_and_the_bought_flag(self) -> None:
        """Melding (2026-11-13): "kijk wat er mis is met de performance van https://shopper.ytm.nl/offers en de links daaronder. het
        duurt regelmatig heel lang (e.g. 10s ofzo?) voor die pagina geladen is." Een bonregel op naam hoort bij het product met die
        naam waarvan een prijs het dichtst bij de betaalde prijs ligt (`prices._nearest_priced`). Een prijs van een naamgenoot buiten
        de lijst kan de bon dus naar dat product verplaatsen, en dan is de aanbieding niet meer eerder gekocht (review van taak 9)."""
        items: list[dict] = [offer("10", "AH Sweet Palermo", 1.99, 2.80, "25% korting", unitSize="2 stuks")]
        with mock.patch.dict(offers.FETCHERS, {"ah": lambda: returned(items)}):
            await offers.sync("ah")
        await self.price("10", "AH Sweet Palermo", 2.80, days_ago=30, size="2 stuks")
        await self.price("11", "AH Sweet Palermo", 2.00, days_ago=30, size="500 g")
        when: str = (date.today() - timedelta(days=20)).isoformat()
        with closing(db(ah_orders)) as conn, conn:
            conn.execute(
                "INSERT INTO ah_receipts (receipt_id, date_time, total, details_synced, first_seen) VALUES ('R1', ?, 3.40, 1, ?)", (when, when)
            )
            conn.execute(
                "INSERT INTO ah_receipt_items (receipt_id, position, product_id, name, quantity, price, amount) VALUES ('R1', 0, NULL, 'AH Sweet Palermo', 1, 3.40, 3.40)"
            )
        client: AppClient = self.client_for(create_app())
        first: ReadResponse = await client.get("/api/offers?store=ah")
        self.assertTrue(first.get_json()["offers"][0]["bought"], "de bon van 3,40 hoort bij de 2 stuks van 2,80")
        await self.price("11", "AH Sweet Palermo", 3.40, days_ago=5, size="500 g")  # de naamgenoot, alleen `prices` gaat omhoog
        again: ReadResponse = await client.get("/api/offers?store=ah", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.get_json()["offers"][0]["bought"], "de bon hoort nu bij de zak van 500 gram")

    async def test_2026_11_13_prices_of_a_few_products_are_looked_up_by_product(self) -> None:
        with closing(db(prices)) as conn:
            sql: str = f"EXPLAIN QUERY PLAN {prices.OBSERVATIONS_SQL.format(marks='?,?')}"
            plan: str = " ".join(str(row[3]) for row in conn.execute(sql, ("ah", "1", "2")))
        self.assertIn("sqlite_autoindex_price_observations_1 (store=? AND product_id=?)", plan)
        self.assertNotIn("price_observations_day", plan)

    async def test_2026_11_13_the_database_is_in_wal(self) -> None:
        with closing(db()) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    async def test_2026_11_13_wal_can_be_turned_off(self) -> None:
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_SQLITE_WAL": "false"}):
            await auth.init_db()
        with closing(db()) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")

    async def test_2026_11_13_a_receipt_that_moves_between_namesakes_reaches_a_twin_on_offer(self) -> None:
        """Melding (2026-11-13): "kijk wat er mis is met de performance van https://shopper.ytm.nl/offers en de links daaronder. het
        duurt regelmatig heel lang (e.g. 10s ofzo?) voor die pagina geladen is." Een bonregel kan ook verschuiven tussen twee
        naamgenoten die allebei buiten de lijst en buiten de familie van een aanbieding vallen. Is een van die twee de tweeling van een
        aanbieding (`prices._twins`: zelfde naam, merk en verpakking), dan verandert `bought` van die aanbieding toch (re-review van taak 9)."""
        items: list[dict] = [offer("20", "AH Paprika rood", 1.99, 2.80, "25% korting", unitSize="2 stuks", brand="AH")]
        with mock.patch.dict(offers.FETCHERS, {"ah": lambda: returned(items)}):
            await offers.sync("ah")
        # 21 is de tweeling van 20 (in een oude aanbieding met dezelfde naam), maar zijn bewaarde prijs heet "AH Puntpaprika", net als 22.
        with closing(db(offers)) as conn, conn:
            conn.execute(
                "INSERT INTO offer_history (store, product_id, title, brand, unit_size, price, first_seen, last_seen, ended_at) "
                "VALUES ('ah', '21', 'AH Paprika rood', 'AH', '2 stuks', 1.89, '2026-01-05T00:00:00+00:00', '2026-01-11T23:59:59+00:00', '2026-01-11T23:59:59+00:00')"
            )
        await self.price("21", "AH Puntpaprika", 2.80, days_ago=30, size="2 stuks")
        await self.price("22", "AH Puntpaprika", 2.00, days_ago=30, size="500 g")
        when: str = (date.today() - timedelta(days=20)).isoformat()
        with closing(db(ah_orders)) as conn, conn:
            conn.execute(
                "INSERT INTO ah_receipts (receipt_id, date_time, total, details_synced, first_seen) VALUES ('R2', ?, 3.40, 1, ?)", (when, when)
            )
            conn.execute(
                "INSERT INTO ah_receipt_items (receipt_id, position, product_id, name, quantity, price, amount) VALUES ('R2', 0, NULL, 'AH Puntpaprika', 1, 3.40, 3.40)"
            )
        client: AppClient = self.client_for(create_app())
        first: ReadResponse = await client.get("/api/offers?store=ah")
        self.assertTrue(first.get_json()["offers"][0]["bought"], "de bon van 3,40 hoort bij 21, de tweeling van 20")
        await self.price("22", "AH Puntpaprika", 3.40, days_ago=5, size="500 g")  # alleen `prices` gaat omhoog
        again: ReadResponse = await client.get("/api/offers?store=ah", headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.get_json()["offers"][0]["bought"], "de bon hoort nu bij 22, dus 20 en 21 zijn niet meer gekocht")


class WeeklyPriceArchiveTest(test_price_archive.ArchiveCase):
    """Weekprijzen behouden hun bron en het latere verzameltijdstip."""

    async def test_2026_11_13_weekly_prices_survive_both_exports_and_import(self) -> None:
        # "Weekprijzen verdwijnen uit prijsarchief export": historische weken zijn later verzameld.
        suffix: str
        document: str
        for suffix, document in (
            ("", "prices/ah/2022-07.jsonl"),
            ("?format=site", "data/ah/prices/2022-001.json"),
        ):
            with self.subTest(format=suffix or "archive"):
                conn: sqlite3.Connection
                with closing(self.connect()) as conn, conn:
                    conn.execute("DELETE FROM price_observations")
                    conn.execute(
                        "INSERT INTO price_observations "
                        "(store, product_id, day, source, title, brand, unit_size, price, seen_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("ah", "8001", "2022-07-04", "ahprijsindex", "AH Halfvolle melk", "AH", "1 l", 1.39, "2026-11-13T10:00:00+00:00"),
                    )
                response: Any = await self.admin.post("/api/price-archive/export" + suffix)
                self.assertEqual(response.status_code, 200)
                payload: bytes = response.get_data()
                archive: zipfile.ZipFile
                with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                    self.assertIn(document, archive.namelist())
                    records: list[dict[str, Any]] = (
                        json.loads(archive.read(document)) if suffix else [json.loads(line) for line in archive.read(document).splitlines()]
                    )
                    self.assertEqual(len(records), 1)
                    self.assertEqual(
                        (records[0]["day"], records[0]["source"], records[0]["seen_at"], records[0]["price"]),
                        ("2022-07-04", "ahprijsindex", "2026-11-13T10:00:00+00:00", 1.39),
                    )
                    if suffix:
                        jsonschema.Draft202012Validator(json.loads(archive.read("schemas/ah.schema.json"))).validate(records)
                with closing(self.connect()) as conn, conn:
                    conn.execute("DELETE FROM price_observations")
                await self.run_import(payload)
                restored: list[dict[str, Any]] = self.rows("price_observations")
                self.assertEqual(
                    [(row["store"], row["day"], row["source"], row["seen_at"], row["price"]) for row in restored],
                    [("ah", "2022-07-04", "ahprijsindex", "2026-11-13T10:00:00+00:00", 1.39)],
                )


async def test_2026_11_13_shared_weekly_prices_default_without_accounts(data_dir: Path, monkeypatch: Any) -> None:
    """2026-11-13: shared historical AH prices were never fetched automatically."""
    from datetime import datetime, timezone

    from mealieshopper import price_archive_sync, shared_price_overlay, shared_prices

    monkeypatch.delenv("MEALIESHOPPER_SHARED_PRICES", raising=False)
    assert price_archive_sync.enabled()
    with (
        mock.patch.object(shared_prices, "refresh_if_due", mock.AsyncMock(return_value={"changed": False})) as shared,
        mock.patch.object(shared_price_overlay, "reconcile_if_due", mock.AsyncMock()) as overlay,
        mock.patch.object(price_archive_sync, "run_if_due", mock.AsyncMock()) as legacy,
        mock.patch.object(offers_schedule, "_claim", mock.AsyncMock(return_value=False)),
    ):
        await offers_schedule.run_if_due(datetime(2026, 11, 13, 6, tzinfo=timezone.utc))
    shared.assert_awaited_once()
    overlay.assert_awaited_once()
    legacy.assert_not_awaited()


class WeeklyCaptureBoundsTest(unittest.TestCase):
    def test_2026_11_13_weekly_capture_dates_keep_their_validation_bounds(self) -> None:
        # "Weekprijzen verdwijnen uit prijsarchief export": alleen de prijsindex mag later verzameld zijn.
        bounds: price_archive.Today = price_archive.Today()
        bounds.today = date(2026, 11, 13)
        bounds.later = date(2027, 11, 14)
        row: dict[str, Any] = {
            "store": "ah",
            "product_id": "8001",
            "day": "2022-07-04",
            "source": "ahprijsindex",
            "title": "AH Halfvolle melk",
            "price": 1.39,
            "seen_at": "2026-11-13T10:00:00+00:00",
        }
        self.assertEqual(price_archive.normalise_price(row, bounds)[3], "ahprijsindex")
        changes: dict[str, str]
        reason: str
        for changes, reason in (
            ({"seen_at": "2022-07-03T23:59:59+00:00"}, "seen_at"),
            ({"seen_at": "2027-11-15T00:00:00+00:00"}, "date_range"),
            ({"source": "search"}, "seen_at"),
            ({"source": "archive_search"}, "seen_at"),
            ({"source": "public_press_release"}, "seen_at"),
            ({"source": "public_observed_unknown"}, "seen_at"),
            ({"store": "jumbo", "seen_at": "2022-07-04T00:00:00+00:00"}, "source"),
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(price_archive.RowError) as error:
                    price_archive.normalise_price({**row, **changes}, bounds)
                self.assertEqual(error.exception.reason, reason)


@unittest.skipUnless(shutil.which("node"), "Node is niet geinstalleerd")
class WatchedSizeWithoutPackagingTest(unittest.TestCase):
    def test_2026_11_14_a_known_size_is_not_shown_as_packaging_unknown(self) -> None:
        # "Hij geeft verpakking onbekend als ik een test uitvoer, maar de verpakkingsgrootte staat er wel bij": bij Aviko Oma's
        # smulfriet (750 g, geen verpakkingswoord in de naam) stond "Maat en verpakking: 750 g · verpakking onbekend". Nu staat er
        # alleen de maat; met een bekend soort verpakking blijven ze samen staan.
        root = Path(__file__).resolve().parent.parent
        script = (root / "static" / "watched.js").read_text(encoding="utf-8")
        element = "{ addEventListener() {}, innerHTML: '', value: '', clientWidth: 600 }"
        prelude = f"""{SAFE_URL_JS}
const el = () => ({element});
const $ = () => el();
const document = {{ querySelector: () => el() }};
const window = {{ addEventListener() {{}} }};
const t = (key, params) => key + (params ? JSON.stringify(params) : "");
const tn = t;
const escapeHtml = (value) => String(value);
const storeImage = (url) => url;
const storeDisplayName = (key) => key;
const offerHistoryPrice = (value) => `€${{value.toFixed(2)}}`;
const offerHistoryDay = (iso) => (iso ? Date.parse(String(iso).slice(0, 10)) / 86400000 : null);
const offerHistoryDayText = (day) => String(day);
const offerHistoryStat = (label, value) => `<div>${{label}}=${{value}}</div>`;
const priceHistoryPath = () => "/offers/history";
const jsonFetch = () => Promise.reject(new Error("geen server"));
const message = () => {{}};
const STORES = {{ ah: {{ name: "Albert Heijn" }} }};
const I18N = {{ formatNumber: (value) => String(value) }};
"""
        product = {
            "store": "ah",
            "productId": "1",
            "title": "Aviko Oma's smulfriet",
            "brand": "Aviko",
            "unitSize": "750 g",
            "packaging": None,
            "price": 2.89,
            "regular": 2.89,
            "points": [{"day": "2026-11-14", "price": 2.89, "regular": 2.89, "onOffer": False, "unitSize": "750 g", "packaging": None}],
            "changes": [],
            "savedImages": [],
        }
        bag = {**product, "title": "Aviko Frites zak", "packaging": "bag"}
        run = f"""{prelude}
{script}
console.log(JSON.stringify([watchedDetailHtml({json.dumps(product)}, 600), watchedDetailHtml({json.dumps(bag)}, 600)]));"""
        result = subprocess.run(["node", "-e", run], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        unknown, known = json.loads(result.stdout)
        self.assertIn("<div>watched.stat.size=750 g</div>", unknown)
        self.assertNotIn("watched.pack.unknown", unknown)
        self.assertIn("<div>watched.stat.packaging=750 g · watched.pack.bag</div>", known)


async def test_2026_11_17_offers_after_a_catalogue_write_reindex_only_the_touched_product(data_dir: Path, monkeypatch: Any) -> None:
    """Melding (2026-11-17): "Aanbiedingen vers geopend nog steeds traag: na een schrijfactie in de catalogus rekende /api/offers
    seconden".

    Elke schrijfactie in een tabel van de catalogus maakte het hele voorbereide leesmodel ongeldig, ook een prijs van een product
    dat niet in de aanbieding is en een eigen koppeling van de nachtelijke run (`loose_names`). Tot de volgende start of nacht nam
    elke aanvraag dan de trage weg: de folderregels met een Python-functie over alle folderproducten van `offer_history`
    (`ms_folder_candidate`) en het opnieuw koppelen van alle bonregels met een scan over alle namen. In productie 6,3 s. Nu zet een
    trigger alleen het geraakte product klaar (`shared_price_dirty`), en werkt de aanvraag alleen dat product bij."""
    from mealieshopper import shared_price_overlay, shared_price_readmodel, telemetry

    monkeypatch.setenv("MEALIESHOPPER_SHARED_PRICES", "true")
    monkeypatch.setenv("MEALIESHOPPER_TELEMETRY", "true")
    monkeypatch.setenv("PASSKEY_AUTH_ENABLED", "false")
    today: str = prices._now()[:10]
    async with ah_orders._connect():
        pass
    async with price_import._connect():
        pass
    async with prices._connect() as conn:
        await conn.executemany(
            "INSERT INTO price_observations(store,product_id,day,source,title,brand,unit_size,price,seen_at) VALUES('ah',?,?,'search',?,'AH',?,?,?)",
            [
                ("1", today, "AH Halfvolle melk", "1 l", 1.29, today + "T08:00:00+00:00"),
                ("2", today, "AH Basmati rijst", "1 kg", 2.49, today + "T08:00:00+00:00"),
            ],
        )
        await conn.execute(
            "INSERT INTO offers(store,product_id,position,title,brand,unit_size,price) VALUES('ah','1',0,'AH Halfvolle melk','AH','1 l',0.99)"
        )
        await conn.execute(
            "INSERT INTO offer_history(store,product_id,title,first_seen,last_seen) VALUES('ah','folder:1','Alle AH Halfvolle melk',?,?)",
            (today + "T05:00:00+00:00", today + "T05:00:00+00:00"),
        )
        await conn.execute("INSERT INTO ah_receipts(receipt_id,date_time,first_seen,details_synced) VALUES('r1',?,?,1)", (today + "T10:00:00", today))
        await conn.execute(
            "INSERT INTO ah_receipt_items(receipt_id,position,product_id,name,quantity,price) VALUES('r1',0,NULL,'AH HALFVOLLE MELK',1,1.29)"
        )
        await conn.commit()
    await shared_price_overlay.prepare("ah")
    # De schrijfacties: een eigen koppeling die bij geen bonregel hoort (zoals de meting) en een prijs van een product buiten de aanbiedingen.
    async with prices._connect() as conn:
        await conn.execute(
            "INSERT INTO product_links(store,kind,key,product_id,title,brand,unit_size,image,source_name,created_at,origin) "
            "VALUES('ah','name','zz-probe','999999999','probe','','','','probe',?,'exact')",
            (today,),
        )
        await conn.execute("DELETE FROM product_links WHERE key='zz-probe'")
        await conn.execute(
            "INSERT INTO price_observations(store,product_id,day,source,title,brand,unit_size,price,seen_at) "
            "VALUES('ah','2',?,'ahprijsindex','AH Basmati rijst','AH','1 kg',2.39,?)",
            (prices._days_ago(today, 7), today + "T09:00:00+00:00"),
        )
        await conn.commit()

    indexed: list[list[str]] = []
    original_index: Any = shared_price_readmodel.index_batch

    async def index_batch(conn: Any, snapshot: Any, store: str, day: str, ids: list[str]) -> None:
        indexed.append(list(ids))
        await original_index(conn, snapshot, store, day, ids)

    queries: list[str] = []
    original_query: Any = telemetry.Recording.add_query

    def add_query(self: Any, seconds: float, label: str) -> None:
        queries.append(label)
        original_query(self, seconds, label)

    monkeypatch.setattr(shared_price_readmodel, "index_batch", index_batch)
    monkeypatch.setattr(telemetry.Recording, "add_query", add_query)
    app: Any = create_app()
    async with app.test_app() as running:
        response: Any = await running.test_client().get("/api/offers?store=ah")
        assert response.status_code == 200
        body: dict[str, Any] = await response.get_json()
    assert body["offers"][0]["verdict"]["regular"]["price"] == 1.29
    assert indexed == [["2"]], indexed
    assert queries, "de telemetrie mat geen enkele query"
    assert not [sql for sql in queries if "ms_folder_candidate" in sql], "folderregels zonder leesmodel"
    assert not [sql for sql in queries if "WITH names AS MATERIALIZED" in sql], "alle bonregels opnieuw gekoppeld"


class JumboLoginWithoutConsoleCodeTest(test_jumbo.TempDataDirTest):
    def test_2026_11_24_the_resume_address_from_firefox_is_explained_instead_of_failing_twice(self) -> None:
        # Melding #347: "Krijg een foutmelding bij koppeling met Jumbo, waarin geen callback code in developer mode te zien is. In de console
        # staat Prevented navigation to https://auth.jumbo.com/authorize/resume?state=... due to an unknown protocol. Als ik die auth state
        # opgeef als link krijg ik 'jumbo fout' en als ik https:// weglaat krijg ik 'This code belongs to a different login attempt'."
        # De console toont hier het tussenadres (/authorize/resume), niet de doorverwijzing naar jumbo://; de code staat dan alleen in de
        # Location-header van het antwoord op dat verzoek (tabblad Netwerk). De koppeling zegt dat nu, in plaats van "Jumbo fout" (geen
        # lopende login: een RuntimeError die de route als 424 meldde) of "een andere inlogpoging" (het state= is van Auth0, niet van ons).
        resume = "https://auth.jumbo.com/authorize/resume?state=123eenlangestring456"
        with self.assertRaises(jumbo.JumboAuthError) as raised:  # geen lopende login: de tekst van onszelf, geen "Jumbo fout"
            run(jumbo.link_account("jumbo://callbacks/login?code=abc"))
        self.assertIn("lopende Jumbo-login", str(raised.exception))
        for login in (False, True):
            if login:
                run(jumbo.start_login())
            for pasted in (resume, resume.removeprefix("https://")):
                with self.subTest(login=login, pasted=pasted), self.assertRaises(jumbo.JumboAuthError) as raised:
                    run(jumbo.link_account(pasted))
                self.assertIn("Location: jumbo://callbacks/login?code=", str(raised.exception))
                self.assertNotIn("andere inlogpoging", str(raised.exception))


# 2026-11-24: een product dat AH deze week in de bonus had, stond niet bij de aanbiedingen. Om 05:00, bij de nachtelijke run, gaf
# de GraphQL van AH de bonus zonder productgegevens: titel, merk, maat en foto waren null (de auditlog, elke nacht sinds 14 november).
# De app las dat als een lege bonus en viel zonder melding terug op dertig zoekopdrachten naar etenswaren. Die vervingen de volledige
# lijst van ruim 3100 producten door een stuk of 480, zonder huishouden en drogisterij.
class BonusWithoutProductDetailsTest(test_offers.TempDataDirTest):
    START: ClassVar[str] = "2026-11-23"
    END: ClassVar[str] = "2026-11-29"

    def setUp(self) -> None:
        super().setUp()

        class BonusDay(date):
            @classmethod
            def today(cls) -> date:
                return cls(2026, 11, 24)

        # CI-melding 2026-12-05: alleen AH gebruikte de testdatum; het datumfilter las de bonus als verlopen.
        for module in (ah, offers, deals):
            patcher = mock.patch.object(module, "date", BonusDay)
            patcher.start()
            self.addCleanup(patcher.stop)

    def feed(self, titled: bool) -> dict[str, Any]:
        product: dict[str, Any] = test_offers._gql_product(500001, "AH Keukenpapier", 3.99)
        if not titled:  # zoals AH hem om 05:00 gaf: alleen het id en de prijs
            product = {**product, "title": None, "brand": None, "salesUnitSize": None, "imagePack": None}
        promotion: dict[str, Any] = test_offers._promotion("900001", "1 stuk 50%", self.START, self.END, [product], category="Huishouden")
        return {"bonusPeriods": [{"startDate": self.START, "endDate": self.END, "weekNumber": 48}], "bonusPromotions": [promotion]}

    def sync_all(self, titled: bool) -> tuple[dict[str, Any], mock.MagicMock]:
        food: list[dict[str, Any]] = [{"id": "1", "title": "Kipfilet", "price": 3.0}]
        with (
            mock.patch.object(offers, "linked", side_effect=lambda store: store == "ah"),
            mock.patch.object(ah, "get_token", return_value="t"),
            mock.patch.object(ah, "_graphql_partial", side_effect=lambda *args: (self.feed(titled), [])),
            mock.patch.object(ah, "_request_json", side_effect=ah.AhHttpError("404: Failed dependency", 404)),
            mock.patch.object(ah, "_bonus_from_search", return_value=food) as search,
        ):
            result: dict[str, Any] = run(offers.sync_all())
        return result, search

    def titles(self) -> list[str]:
        return [offer["title"] for offer in run(offers.load("ah"))["offers"]]

    def test_2026_11_24_a_bonus_without_product_details_keeps_the_full_list(self) -> None:
        self.sync_all(titled=True)
        self.assertEqual(self.titles(), ["AH Keukenpapier"])
        with self.assertLogs(offers.log, "WARNING") as logs:
            result, search = self.sync_all(titled=False)
        self.assertTrue(result["stores"]["ah"]["retry"], "later opnieuw proberen")
        self.assertIn("zonder productgegevens", result["stores"]["ah"]["error"])
        search.assert_not_called()  # de zoekopdrachten zouden de volledige lijst vervangen door een deel
        self.assertEqual(self.titles(), ["AH Keukenpapier"], "de bewaarde lijst blijft staan")
        self.assertIn("zonder productgegevens", "\n".join(logs.output), "de fout staat in de log")

    def test_2026_11_24_the_nightly_run_tries_ah_again_later_in_the_morning(self) -> None:
        nightly: datetime = datetime(2026, 11, 24, 5, 0, tzinfo=timezone.utc)
        result, _ = self.sync_all(titled=False)
        run(offers_schedule._record("scheduled", result, nightly))
        jitter = mock.patch.object(offers_schedule, "RETRY_JITTER_MINUTES", 0)  # precies een uur, de spreiding: RandomTimeTest
        jitter.start()
        self.addCleanup(jitter.stop)
        with mock.patch.object(offers, "sync_all", side_effect=AssertionError("alleen de winkel die het opnieuw moet proberen")):
            self.assertFalse(run(offers_schedule.retry_if_due(nightly + timedelta(minutes=15))), "pas na een uur")
            with mock.patch.object(offers, "sync", side_effect=ah.BonusIncomplete("nog steeds zonder productgegevens")):
                self.assertTrue(run(offers_schedule.retry_if_due(nightly + timedelta(hours=1))))
            self.assertFalse(run(offers_schedule.retry_if_due(nightly + timedelta(hours=1, minutes=15))), "een keer per uur")
            with (
                mock.patch.object(ah, "get_token", return_value="t"),
                mock.patch.object(ah, "_graphql_partial", side_effect=lambda *args: (self.feed(True), [])),
                mock.patch.object(prices, "warm_catalogues", return_value=None) as catalogues,
            ):
                self.assertTrue(run(offers_schedule.retry_if_due(nightly + timedelta(hours=3))), "om 08:00 is AH er weer")
            catalogues.assert_called_once()
            self.assertFalse(run(offers_schedule.retry_if_due(nightly + timedelta(hours=4))), "gelukt: niets meer te doen")
        status: dict[str, Any] = run(offers_schedule.status(nightly + timedelta(hours=4)))
        self.assertEqual(status["lastResult"]["stores"]["ah"]["count"], 1)
        self.assertNotIn("retry", status["lastResult"]["stores"]["ah"])
        self.assertEqual(self.titles(), ["AH Keukenpapier"])

    def test_2026_11_24_the_retries_stop_six_hours_after_the_nightly_run(self) -> None:
        nightly: datetime = datetime(2026, 11, 24, 4, 0, tzinfo=timezone.utc)
        run(offers_schedule._record("scheduled", {"stores": {"ah": {"error": "zonder productgegevens", "retry": True}}}, nightly))
        with mock.patch.object(offers, "sync_store", side_effect=AssertionError("na het venster geen poging meer")):
            self.assertFalse(run(offers_schedule.retry_if_due(nightly + offers_schedule.RETRY_WINDOW)))
        with mock.patch.object(offers, "sync_store", return_value={"error": "nog niet", "retry": True}) as sync_store:
            self.assertTrue(run(offers_schedule.retry_if_due(nightly + offers_schedule.RETRY_WINDOW - timedelta(minutes=15))))
        sync_store.assert_awaited_once_with("ah")


class MarleySpoonRecipeOnTheNextSiteTest(test_marleyspoon.TempDataDirTest):
    def test_2026_11_29_a_recipe_of_the_new_marley_spoon_site_opens_and_imports_again(self) -> None:
        # Melding #350: "Marley Spoon gaf het recept in een onbekend formaat" bij het openen van een recept van Marley Spoon (4.31.0).
        # De site is een Next.js-site geworden: de receptpagina heeft geen bezoekerstoken (`gon.api_token`) meer, waarmee de app het
        # receptdetail bij de API opvroeg, maar geeft het recept zelf mee in de gegevens van de pagina (`self.__next_f`). Dat lezen we
        # nu, met een verzoek en zonder token; een pagina in de oude vorm gaat nog via het token.
        with served(side_effect=[test_marleyspoon.next_page(test_marleyspoon.PAGE_DETAIL)]) as ask:
            recipe: dict[str, Any] = run(marleyspoon.get_recipe(test_marleyspoon.SLUG))
        self.assertEqual(len(ask.calls), 1, "alleen de receptpagina, geen API")
        self.assertEqual(recipe["ingredients"], ["150g bulgur", "peper en zout"])
        self.assertEqual(recipe["steps"], ["Bulgur koken: Voeg de bulgur toe.\nRoer door."])
        self.assertEqual(marleyspoon.jsonld(recipe)["totalTime"], "PT40M")
        with served(side_effect=test_marleyspoon.detail_requests()) as ask:  # de oude vorm blijft werken
            self.assertEqual(run(marleyspoon.get_recipe(test_marleyspoon.SLUG))["minutes"], 30)
        self.assertEqual(len(ask.calls), 2)


class PicnicDeviceIdTest(test_picnic.TempDataDirTest):
    def test_2026_12_06_every_installation_sends_picnic_its_own_device_id(self) -> None:
        # Melding #362: "Picnic koppelen geeft 403 door de vaste x-picnic-did-header, niet door het netwerk" (4.33.6). Elke installatie
        # stuurde hetzelfde apparaat-id 598F770380CA54B6 mee, en dat weert Picnic sinds december 2026 met een kale 403-pagina, vanaf
        # elk netwerk. Zonder dat id, of met een ander, komt de login gewoon bij Picnic aan. Nu maakt elke installatie een eigen id
        # en houdt dat vast; de melding bij een kale 403 noemt niet meer alleen het netwerk.
        refused: httpx.Response = test_picnic.response({"error": {"code": "AUTH_INVALID_CRED", "message": "nope"}}, status=401)
        with served(return_value=refused) as ask:
            for _ in range(2):
                with self.assertRaises(picnic.PicnicAuthError):
                    run(picnic.login("jan@example.com", "fout"))
        sent: set[str] = {call.request.headers[picnic.DEVICE_HEADER] for call in ask.calls}
        self.assertEqual(len(sent), 1, "elke aanvraag hetzelfde id")
        device: str = sent.pop()
        self.assertRegex(device, r"^[0-9A-F]{16}$", "zoals de Picnic-app het stuurt")
        self.assertNotEqual(device, "598F770380CA54B6", "niet meer het vaste id dat Picnic weert")
        self.assertNotIn(picnic.DEVICE_HEADER, picnic.HEADERS)
        picnic._device_ids.clear()  # zoals na een herstart: het id komt uit de database
        self.assertEqual(run(picnic.device_id()), device)
        self.assertEqual(run(auth.get_setting(picnic.SETTING_DEVICE_ID)), device)
        self.assertNotIn(picnic.SETTING_DEVICE_ID, backup.SECRET_KEYS, "hoort bij deze installatie, niet in de back-up")
        self.assertNotIn(picnic.SETTING_DEVICE_ID, backup.PLAIN_SETTINGS)
        with tempfile.TemporaryDirectory() as other, mock.patch.dict(os.environ, {"MEALIESHOPPER_DATA_DIR": other}):
            run(auth.init_db())
            self.assertNotEqual(run(picnic.device_id()), device, "een andere installatie, een ander id")
        with served(return_value=test_picnic.blocked_page()):
            with self.assertRaises(picnic.PicnicBlockedError) as caught:
                run(picnic.login("jan@example.com", "goed"))
        self.assertIn("nieuwere versie van MealieShopper", str(caught.exception))


class PicnicRoutesReportTest(test_picnic.TempDataDirTest):
    """Een Picnic zoals het rapport van de verkenner van 7 december 2026 het liet zien: de pagina van de acties heet `promo-page-root`,
    en de gokken `deals-page-root`, `promotions-page-root` en `promotions-page`, `/lists` en `/my_store` geven 404."""

    DEAD = ("/pages/deals-page-root", "/pages/promotions-page-root", "/pages/promotions-page", "/lists", "/my_store")
    EXISTING = (  # pagina's die het rapport wel kon lezen, hier zonder inhoud
        "product-details-page-root",
        "saved-deep-dive-page-content",
        "cookbook-page-content",
        "meals-page-root",
        "meals-purchase-page-root",
    )
    TABS: ClassVar[list[dict[str, Any]]] = [
        {"id": "home-tab", "tab_type": "PAGE", "title": "Ontdek", "target": {"type": "PICNIC_PAGE_REFERENCE", "reference": "home_page_root"}},
        {"id": "meals-page", "tab_type": "PAGE", "title": "Koken", "target": {"type": "PICNIC_PAGE_REFERENCE", "reference": "meals-page-root"}},
        {"id": "legacy-cart", "tab_type": "CART", "title": "Mandje"},
    ]

    def setUp(self) -> None:
        super().setUp()
        run(picnic.save_auth_key("key"))
        delay: Any = mock.patch.object(picnic, "OFFER_PAGE_DELAY", 0)
        delay.start()
        self.addCleanup(delay.stop)
        self.asked: list[str] = []
        pages: dict[str, Any] = {
            # De startpagina verwijst met `nl.picnic-supermarkt://` naar de pagina van de acties, zoals de kop *Acties van de week >*.
            "home_page_root": {"body": {"children": [{"target": "nl.picnic-supermarkt://store/page;id=promo-page-root"}]}},
            "promo-page-root": test_offers_stores.page(
                test_offers_stores.tile("s1", "Kaas", 299, 399, "2e halve prijs"), links=["promo-group-deep-dive,promo_group_id=g1"]
            ),
            "promo-group-deep-dive?promo_group_id=g1": test_offers_stores.page(test_offers_stores.tile("s2", "Brood", 99, 149, "1+1 gratis")),
        }

        def authed(method: str, path: str, **kwargs: Any) -> Any:
            self.asked.append(path)
            if path == "/bootstrap":
                return {"tabs": self.TABS}
            if path.startswith("/pages/search-page-results"):
                return test_picnic.search_page(test_picnic.tile("s1", "Melk", "1 l", 129))
            if path.startswith("/pages/"):
                reference: str = path.split("/pages/", 1)[1]
                if reference in pages:
                    return pages[reference]
                if reference.split("?")[0] in PicnicRoutesReportTest.EXISTING:
                    return {"body": {}}
            if path == "/deliveries/summary":
                return []
            if path in ("/user", "/cart") or path.startswith("/suggest"):
                return {} if path != "/suggest?search_term=melk" else [{"id": "x", "suggestion": "melk", "type": "SEARCH_SUGGESTION"}]
            raise RuntimeError('404: {"error": {"code": "NOT_FOUND", "message": "geheim"}}')

        patcher: Any = mock.patch.object(picnic, "_authed", side_effect=authed)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_2026_12_07_the_picnic_check_no_longer_lists_routes_that_do_not_exist(self) -> None:
        # Melding #362 (reactie van 7 december 2026): na het koppelen meldde Koppeling controleren "29 van 34 routes werken", en de
        # eigenaar zag "31 van 36". De vijf die faalden bestaan bij Picnic niet: drie gokken voor een aanbiedingenpagina (404), en
        # `/lists` en `/my_store` (404). De echte pagina met de acties, `promo-page-root`, stond in het rapport alleen als gevolgde
        # verwijzing. Nu is zij de pagina voor de aanbiedingen en vraagt de app de gokken niet meer.
        report: dict[str, Any] = run(picnic_explore.explore())
        failed: list[str] = [probe["name"] for probe in report["probes"] if not probe["ok"]]
        self.assertEqual(failed, [], "elke route die het rapport vraagt, werkt")
        self.assertEqual(report["ok"], len(report["probes"]))
        for path in self.DEAD:
            self.assertNotIn(path, self.asked)
        names: list[str] = [probe["name"] for probe in report["probes"]]
        self.assertIn("aanbiedingen: GET pages/promo-page-root", names)
        self.assertEqual(
            names.count("aanbiedingen: GET pages/promo-page-root"), 1, "een pagina die al in de lijst staat, wordt niet nog eens gevolgd"
        )
        # Het rapport van 7 december liet "verwijzingen over aanbiedingen" leeg op de startpagina: de kaarten verwijzen met `nl.picnic-supermarkt://`.
        home: dict[str, Any] = next(probe for probe in report["probes"] if probe["name"] == "aanbiedingen: GET pages/home_page_root")
        self.assertTrue(any("promo-page-root" in link for link in home["info"]["verwijzingen over aanbiedingen"]), home["info"])
        self.assertNotIn("geheim", json.dumps(report))

    def test_2026_12_07_the_offers_start_on_the_page_of_the_promotions_and_ask_no_guessed_pages(self) -> None:
        found: list[dict[str, Any]] = run(picnic.get_offers())
        self.assertEqual(sorted(offer["id"] for offer in found), ["s1", "s2"], "de pagina zelf en de actie waar hij naar verwijst")
        pages: list[str] = [path for path in self.asked if path.startswith("/pages/")]
        self.assertEqual(pages[0], "/pages/promo-page-root", "geen gokken voor de echte pagina")
        for path in self.DEAD:
            self.assertNotIn(path, self.asked)
        self.assertNotIn("/pages/home_page_root", self.asked, "de startpagina is alleen nog de laatste redding")


class FrozenCubesIngredientTest(unittest.TestCase):
    def test_2026_12_10_blokjes_is_a_unit_so_the_store_searches_for_the_ingredient(self) -> None:
        # Melding #365: "Zoeken artikelen gaat soms heel erg mis" (4.33.5). De controlelijst stelde bij AH voor "2 blokjes diepvriesgember"
        # en "2 blokjes diepvriesknoflook" allebei "Meester & Zn. Gerookte spekreepjes" voor. Mealie had de regels niet geanalyseerd en
        # `ingredients.normalize` kende "blokjes" niet als eenheid: het ingrediënt werd "blokjes diepvriesgember", en AH zoekt bij die
        # term alleen op "blokjes" (spek- en hamblokjes, bouillonblokjes). Nu is "blokjes" de eenheid en zoekt de winkel op het
        # ingrediënt zelf (`shopQuery` in shopping.js neemt de naam van het ingrediënt).
        from mealieshopper import mealie

        lines: list[str] = ["2 blokjes diepvriesgember", "2 blokjes diepvriesknoflook", "1 blokje pure chocolade"]
        body: dict[str, Any] = {
            "name": "Wokschotel",
            "recipeIngredient": [
                {"quantity": 1, "unit": None, "food": None, "note": line, "display": f"1 {line}", "originalText": line} for line in lines
            ],
        }
        with (
            mock.patch.object(mealie, "_endpoint", new_callable=mock.AsyncMock, return_value=("https://m.example", "t")),
            served(return_value=httpx.Response(200, json=body)),
        ):
            recipe: dict[str, Any] = run(mealie.get_recipe("wokschotel"))
        found: list[dict[str, Any]] = recipe["recipeIngredient"]
        self.assertEqual([line["food"]["name"] for line in found], ["diepvriesgember", "diepvriesknoflook", "pure chocolade"])
        self.assertEqual([line["unit"]["name"] for line in found], ["blokjes", "blokjes", "blokje"])
        self.assertEqual([line["quantity"] for line in found], [2, 2, 1])
        self.assertEqual([line["display"] for line in found], lines, "de regel op de boodschappenlijst blijft hetzelfde")


class JumboOpenOrderBasketTest(test_jumbo.TempDataDirTest):
    """Melding #367 (18 december 2026): "when an order is open, 'put in my Jumbo basket' either creates a stray basket or can't touch
    the order". Jumbo heeft naast het gewone mandje een aanpasmandje (`AMENDORDER`) voor een open bestelling die je aanpast.
    MealieShopper stuurde altijd `ECOMMERCE`: liep er een aanpassing, dan kwamen de producten in een nieuwe bestelling en bleef de
    open bestelling zoals hij was. Gewichtsartikelen (SKU op `KGR`) stonden met aantal 1 in het mandje, omdat Jumbo het aantal als
    kommagetal (`10.0`) geeft."""

    def setUp(self) -> None:
        super().setUp()
        self.link()
        jumbo._access_cache.update(token="acc", expires_at=jumbo.time.time() + 3600)

    def test_2026_12_18_products_go_into_the_order_you_are_changing(self) -> None:
        amend: dict[str, Any] = {"id": "b1", "type": "AMENDORDER", "orderId": 1234567890, "totalProductCount": 1, "lines": []}
        answers: list[dict[str, Any]] = [
            {"activeBasket": {"__typename": "ActiveBasketResult", "basket": amend}},
            {"addBasketLines": {"__typename": "Basket", **amend}},
        ]
        with mock.patch.object(jumbo, "_graphql", side_effect=answers) as graphql:
            result: dict[str, Any] = run(jumbo.add_to_cart([{"productId": "123KGR", "quantity": 1}]))
        sent: dict[str, Any] = graphql.call_args.args[1]["input"]
        self.assertEqual(sent["type"], "AMENDORDER", "niet ECOMMERCE: dat wordt een nieuwe bestelling")
        self.assertEqual(result["amendOrderId"], "1234567890")

    def test_2026_12_18_weight_products_keep_their_quantity(self) -> None:
        basket: dict[str, Any] = {"lines": [{"sku": "123KGR", "quantity": 10.0, "details": {"title": "Gehakt", "price": {"price": 99}}}]}
        item: dict[str, Any] = jumbo.basket_summary(basket)["items"][0]
        self.assertEqual((item["quantity"], item["price"]), (10, 9.9), "niet 1: Jumbo geeft het aantal als 10.0")


class MealieStructuredTimeSecondsTest(unittest.TestCase):
    """Melding #373 (26 december 2026): Mealie v3.30+ bewaart tijden uit de tijdkiezer in `totalTimeSeconds`, `prepTimeSeconds` en
    `performTimeSeconds` en laat `totalTime` leeg (`None`). `recipe_minutes` en `get_meal_plan_with_recipes` lazen alleen de
    oude tekstvelden."""

    def test_2026_12_26_structured_seconds_give_minutes_when_text_fields_are_null(self) -> None:
        from mealieshopper import mealie

        self.assertEqual(mealie.recipe_minutes({"totalTime": None, "totalTimeSeconds": 1800}), 30)
        self.assertEqual(
            mealie.recipe_minutes({"totalTime": None, "prepTimeSeconds": 600, "performTimeSeconds": 1500}),
            35,
        )
        self.assertEqual(mealie.recipe_minutes({"totalTime": "45 min", "totalTimeSeconds": None}), 45)
        self.assertIsNone(mealie.recipe_minutes({"totalTime": None, "totalTimeSeconds": 0}))


class ChoppedVsMincedMeatDietTest(test_recipe_nutrition.NutritionCase):
    """Melding #374 (26 december 2026): "gehakt" en "gehakte" als snijwijze (grof gehakt, gehakte peterselie, notitie "gehakt" bij
    knoflook of paksoi) matchten op `\\bgehakt` in `_MEAT`, waardoor vegetarische recepten als `vlees` werden ingedeeld."""

    def test_2026_12_26_chopped_herbs_and_vegetables_stay_vegan(self) -> None:
        from mealieshopper import recipe_diet

        chopped_lines = [
            "10 g verse koriander, grof gehakt",
            "2 el gehakte peterselie",
            "handje grof gehakte walnoten",
            "2 tl knoflook, gehakt",
            "1 ui (gehakt)",
            "1 el gehaktkruiden",
        ]
        self.assertEqual(recipe_diet.classify(chopped_lines), {"diet": "veganistisch", "proteins": []})

        mealie_recipe = {
            "recipeIngredient": [
                {"food": {"name": "knoflook"}, "note": "gehakt", "display": "2 tl knoflook gehakt", "originalText": "2 tl knoflook gehakt"},
                {"food": {"name": "paksoi"}, "note": "optioneel, gehakt", "display": "100 g paksoi optioneel, gehakt"},
            ]
        }
        self.assertEqual(
            recipe_diet.classify(recipe_diet.ingredient_lines(mealie_recipe)),
            {"diet": "veganistisch", "proteins": []},
        )

    def test_2026_12_26_actual_minced_meat_and_linked_display_texts_keep_their_diet(self) -> None:
        from mealieshopper import recipe_diet

        for line in (
            "300 g gehakt",
            "500 g rundergehakt",
            "half-om-half gehakt",
            "250 g mager gehakt",
            "gehaktballetjes",
            "400 g gehaktmix",
            "2 gehaktschnitzels",
        ):
            self.assertEqual(recipe_diet.classify([line]), {"diet": "", "proteins": ["vlees"]}, line)

        half_om_half = {
            "recipeIngredient": [
                {"food": {"name": "half-om-half"}, "note": "gehakt", "display": "300 g half-om-half gehakt"},
            ]
        }
        self.assertEqual(
            recipe_diet.classify(recipe_diet.ingredient_lines(half_om_half)),
            {"diet": "", "proteins": ["vlees"]},
            "ingrediënt half-om-half met notitie gehakt blijft vlees",
        )
        self.assertEqual(
            recipe_diet.classify(recipe_diet.ingredient_lines({"recipeIngredient": [{"food": {"name": "half-om-half"}, "note": "gehakt"}]})),
            {"diet": "", "proteins": ["vlees"]},
        )

        beef_stock = {
            "recipeIngredient": [
                {"food": {"name": "bouillonblokje"}, "note": "", "display": "1 runderbouillonblokje", "originalText": "1 runderbouillonblokje"},
            ]
        }
        self.assertEqual(
            recipe_diet.classify(recipe_diet.ingredient_lines(beef_stock)),
            {"diet": "", "proteins": []},
            "display en originalText blijven meetellen bij een gekoppeld ingrediënt",
        )

        with_mince_note = {
            "recipeIngredient": [
                {"food": {"name": "pastasaus"}, "note": "met gehakt", "display": "1 pot pastasaus met gehakt"},
            ]
        }
        self.assertEqual(
            recipe_diet.classify(recipe_diet.ingredient_lines(with_mince_note)),
            {"diet": "", "proteins": ["vlees"]},
        )

        veg_mince = {
            "recipeIngredient": [
                {"food": {"name": "gehakt"}, "note": "", "display": "300 g vegetarisch gehakt", "originalText": "300 g vegetarisch gehakt"},
            ]
        }
        self.assertEqual(
            recipe_diet.classify(recipe_diet.ingredient_lines(veg_mince)),
            {"diet": "vegetarisch", "proteins": []},
        )

    async def test_2026_12_26_cached_recipes_recompute_derived_once_after_update(self) -> None:
        import time

        from helpers import routes

        from mealieshopper import mealie, recipe_nutrition

        dahl = test_recipe_nutrition.recipe(
            1,
            "Linzen dahl",
            450,
            recipeIngredient=[
                {"food": {"name": "knoflook"}, "note": "gehakt", "display": "2 tl knoflook gehakt"},
                {"food": {"name": "koriander"}, "note": "grof gehakt", "display": "10 g verse koriander, grof gehakt"},
            ],
            tags=[{"id": "id-Vlees", "name": "Vlees", "slug": "vlees"}],
        )
        bolognese = test_recipe_nutrition.recipe(
            2,
            "Bolognese",
            620,
            recipeIngredient=[{"food": {"name": "gehaktmix"}, "note": "", "display": "400 g gehaktmix"}],
            tags=[{"id": "id-Vlees", "name": "Vlees", "slug": "vlees"}],
        )
        self.add(dahl, bolognese)

        # Cache zoals die er vóór 4.34.2 uitziet: zonder kolom `derived_version`, met de oude `derived` ("vlees") en een verse
        # `synced_at`, terwijl `updatedAt` in Mealie niet veranderde.
        await auth.ensure_db()
        async with auth.connect() as conn:
            await conn.executescript(recipe_nutrition.SCHEMA)
            for table, column, kind in recipe_nutrition.COLUMN_MIGRATIONS:
                if column != "derived_version":
                    await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            now = time.time()
            for item in (dahl, bolognese):
                await conn.execute(
                    """
                    INSERT INTO mealie_recipe_nutrition (recipe_id, slug, name, updated_at, kcal, card, fetched_at, nutrition,
                      tags, categories, minutes, created_at, rating, derived, auto_tags)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        item["slug"],
                        item["name"],
                        item["updatedAt"],
                        450,
                        json.dumps(mealie.recipe_card(item)),
                        now,
                        json.dumps({"calories": 450}),
                        json.dumps([{"slug": "vlees", "name": "Vlees"}]),
                        json.dumps([]),
                        None,
                        "",
                        None,
                        json.dumps({"diet": "", "proteins": ["vlees"]}),
                        json.dumps({"added": ["Vlees"], "declined": []}),
                    ),
                )
            await conn.execute(
                "INSERT INTO mealie_recipe_nutrition_meta (id, base, synced_at) VALUES (1, ?, ?)",
                (mealie.normalize_url(test_recipe_nutrition.URL), now),
            )
            await conn.commit()

        patches: list[tuple[str, list[str]]] = []

        def mock_tags(api: Any) -> None:
            def create_tag(request: httpx.Request) -> httpx.Response:
                name = json.loads(request.content)["name"]
                return httpx.Response(201, json={"id": f"id-{name}", "name": name, "slug": name.lower()})

            def patch(request: httpx.Request, slug: str) -> httpx.Response:
                tags = json.loads(request.content)["tags"]
                patches.append((slug, [tag["name"] for tag in tags]))
                self.recipes[slug] = {**self.recipes[slug], "tags": tags}
                return httpx.Response(200, json=self.recipes[slug])

            api.get(f"{test_recipe_nutrition.URL}/api/organizers/tags").mock(return_value=httpx.Response(200, json={"items": []}))
            api.get(url__regex=rf"^{test_recipe_nutrition.URL}/api/organizers/tags/slug/").mock(return_value=httpx.Response(404))
            api.post(f"{test_recipe_nutrition.URL}/api/organizers/tags").mock(side_effect=create_tag)
            api.patch(url__regex=rf"^{test_recipe_nutrition.URL}/api/recipes/(?P<slug>[a-z0-9-]+)$").mock(side_effect=patch)

        with routes() as api:
            self.mock_mealie(api)
            mock_tags(api)
            found = await recipe_nutrition.search("", {}, wanted=recipe_nutrition.Filters(diet="veganistisch"))
            if recipe_nutrition.tags_running():
                await recipe_nutrition.tags_running()
            self.assertEqual([r["name"] for r in found["recipes"]], ["Linzen dahl"], "derived is direct opnieuw berekend")
            self.assertEqual(recipe_nutrition.refresh_progress(), {"done": 2, "total": 2}, "beide oude rijen één keer opgehaald")
            self.assertEqual(
                patches,
                [("recept-1", ["Veganistisch", "Vegetarisch"])],
                "Vlees is weg bij het veganistische recept en blijft staan bij de gehaktmix",
            )

            # De volgende ronde haalt geen ongewijzigd recept opnieuw op.
            self.details.clear()
            patches.clear()
            await self.refresh()
            if recipe_nutrition.tags_running():
                await recipe_nutrition.tags_running()
            self.assertEqual(self.details, [], "na de eenmalige herberekening geen extra verzoeken")
            self.assertEqual(recipe_nutrition.refresh_progress(), {"done": 0, "total": 0})
            self.assertEqual(patches, [])


class SharedPriceDirtyMissingImportsTest(PricesCase):
    """Melding #377 (27 december 2026): op een installatie zonder geïmporteerde e-mailbevestigingen ontbreekt de tabel
    `imported_purchases`. Zodra een gesynchroniseerde bestelling een `accounts`-rij in `shared_price_dirty` zet, faalt
    `shared_price_dirty.refresh()` met `no such table: imported_purchases` en loopt `shared_price_dirty` niet meer leeg."""

    async def test_2026_12_27_refresh_drains_accounts_dirty_rows_without_imported_purchases_table(self) -> None:
        from mealieshopper import shared_price_dirty, shared_price_overlay

        item = {"productId": 123, "title": "AH Halfvolle melk", "brand": "AH", "unitSize": "1 l", "price": 1.39, "quantity": 1}
        await self.ah_order(1001, "delivered", "2026-12-20", item)
        with mock.patch.object(prices, "_now", return_value="2026-12-27T08:00:00+00:00"):
            await shared_price_overlay.prepare("ah")
        async with prices._connect() as conn:
            self.assertNotIn("imported_purchases", await prices._tables(conn))

        # Een volgende synchronisatie van dezelfde bestelling zet via de trigger een `accounts`-rij in `shared_price_dirty`.
        await self.ah_order(1001, "delivered", "2026-12-20", item)
        async with prices._connect() as conn:
            kinds = {row[0] for row in await conn.execute_fetchall("SELECT kind FROM shared_price_dirty WHERE store='ah'")}
            self.assertIn(shared_price_dirty.ACCOUNTS, kinds)
            with mock.patch.object(shared_price_dirty.log, "warning") as warning:
                clean = await shared_price_dirty.refresh(conn, None, "ah", "2026-12-27")
            self.assertTrue(clean, "refresh mag niet falen als imported_purchases niet bestaat")
            self.assertEqual(warning.call_count, 0)
            self.assertEqual(await conn.execute_fetchall("SELECT * FROM shared_price_dirty WHERE store='ah'"), [])
            self.assertTrue(await shared_price_dirty.ready(conn, "ah", "", "2026-12-27"))


@unittest.skipUnless(shutil.which("node"), "Node is niet geinstalleerd")
class StepIngredientsListTest(unittest.TestCase):
    """Melding #379 (27 december 2026): onder een bereidingsstap stonden de ingrediënten achter elkaar met losse punten ertussen;
    op een telefoon plakten die aan de tekst of kwamen ze alleen op een regel."""

    def test_2026_12_27_the_ingredients_of_a_step_are_a_list_without_separators(self) -> None:
        recipe = test_recipe_view.recipe()
        recipe["steps"][0]["uses"] = [0, 1]
        script = "\n".join([test_recipe_view.PRELUDE, test_recipe_view.view_source(), f"out(renderCookView({json.dumps(recipe)}));"])
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        uses = re.findall(r'<ul class="cook-step__uses"[^>]*>(.*?)</ul>', json.loads(result.stdout), re.S)
        self.assertEqual(
            uses[0], '<li class="cook-step__use"><b>400 g</b> spaghetti</li><li class="cook-step__use">zout naar smaak</li>', "geen losse punten"
        )


class IngredientNoteCommaTest(test_cook_step_links.CookLinksCase):
    """Melding #380 (27 december 2026): Mealie plakt de notitie met een spatie achter het ingrediënt, dus de komma die er bij
    andere porties wel stond ("75 g cheddar, geraspt"), ontbrak bij de gewone porties ("150 g cheddar geraspt")."""

    GRAM: ClassVar[dict[str, Any]] = {"name": "gram", "abbreviation": "g", "useAbbreviation": True}

    def recipe(self) -> dict[str, Any]:
        def line(quantity: float | None, food: str | None, note: str, display: str, unit: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"quantity": quantity, "unit": unit, "food": {"name": food} if food else None, "note": note, "display": display}

        return {
            **test_cook_step_links.recipe(),
            "recipeIngredient": [
                line(150, "cheddar", "geraspt", "150 g cheddar geraspt", self.GRAM),
                line(400, "kidneybonen", "1 blik, afgespoeld", "400 g kidneybonen 1 blik, afgespoeld", self.GRAM),
                line(400, "tomaten", "(cherry) uit blik", "400 g tomaten (cherry) uit blik", self.GRAM),
                line(0.5, "komkommer", "in blokjes", "¹/₂ komkommer in blokjes"),
                line(None, "zout", "naar smaak", "zout naar smaak"),
                line(2, None, "uien", "2 uien"),
                line(125, "crème fraîche", "", "125 g crème fraîche", self.GRAM),
            ],
        }

    async def test_2026_12_27_the_note_has_the_same_comma_at_every_scale(self) -> None:
        from mealieshopper import mealie, recipe_nutrition

        plain = [
            "150 g cheddar, geraspt",
            "400 g kidneybonen, 1 blik, afgespoeld",
            "400 g tomaten (cherry) uit blik",
            "¹/₂ komkommer, in blokjes",
            "zout, naar smaak",
            "2 uien",
            "125 g crème fraîche",
        ]
        double = [
            "300 g cheddar, geraspt",
            "800 g kidneybonen, 1 blik, afgespoeld",
            "800 g tomaten (cherry) uit blik",
            "1 komkommer, in blokjes",
            "zout, naar smaak",
            "4 uien",
            "250 g crème fraîche",
        ]
        plan = [{"id": 1, "recipe": {"slug": "pasta-pesto"}}, {"id": 2, "recipe": {"slug": "pasta-pesto"}, "recipeScale": 2}]
        with (
            test_cook_step_links.routes() as api,
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="thuis"),
            mock.patch.object(mealie, "get_meal_plan", new_callable=mock.AsyncMock, return_value=plan),
            mock.patch.object(recipe_nutrition, "remember", new_callable=mock.AsyncMock) as remember,
        ):
            api.get(test_cook_step_links.RECIPE).mock(return_value=httpx.Response(200, json=self.recipe()))
            detail = (await self.client.get("/api/mealie/recipes/pasta-pesto")).get_json()
            week = await mealie.get_meal_plan_with_recipes("2026-12-27", "2026-12-27")
        self.assertEqual([item["line"] for item in detail["ingredients"]], plain, "Recepten zoeken")
        shown = [[item["display"] for item in entry["recipeDetail"]["recipeIngredient"]] for entry in week]
        self.assertEqual(shown, [plain, double], "het weekmenu, bij de gewone en bij dubbele porties")
        seen = remember.call_args_list[0].args[0]["recipeIngredient"][0]["display"]
        self.assertEqual(seen, "150 g cheddar geraspt", "het dieetfilter rekent met de weergave van Mealie zelf")


class PasskeyIdOnceTest(test_users.UsersTestCase):
    """Melding van 30 december 2026: een passkey-id kan maar een keer worden geregistreerd, zoals WebAuthn voorschrijft."""

    async def test_2026_12_30_a_passkey_id_is_registered_only_once(self) -> None:
        first, second = test_users.FakeAuthenticator(), test_users.FakeAuthenticator()
        second.credential_id = first.credential_id
        anna = await self.join("anna")
        answers: list[int] = []
        for client, phone in ((self.admin, first), (anna, second)):
            options = (await self.post("/api/auth/register/options", client=client)).get_json()["options"]
            response = await self.post("/api/auth/register/verify", {"credential": phone.create(options["challenge"])}, client)
            answers.append(response.status_code)
        self.assertEqual(answers, [200, 409])
        self.assertEqual((await anna.get("/api/auth/status")).get_json()["credentialCount"], 0)
        browser = self.client_for(self.app)
        options = (await self.post("/api/auth/login/options", client=browser)).get_json()["options"]
        done = await self.post("/api/auth/login/verify", {"credential": first.get(options["challenge"])}, browser)
        self.assertEqual((done.status_code, done.get_json().get("username")), (200, "admin"), "de geregistreerde passkey werkt nog")


class SignInTest20261230(test_users.UsersTestCase):
    """2026-12-30: grenzen bij het inloggen gelden voor wie ze raakt, en passkeys en sessies volgen elkaar."""

    AWAY: ClassVar[dict[str, str]] = {"X-Forwarded-For": "203.0.113.200"}

    async def add_passkey(self, phone: test_users.FakeAuthenticator, client: AppClient | None = None) -> ReadResponse:
        options = (await self.post("/api/auth/register/options", client=client)).get_json()["options"]
        return await self.post("/api/auth/register/verify", {"credential": phone.create(options["challenge"])}, client)

    async def signed_in(self, client: AppClient) -> bool:
        return bool((await client.get("/api/auth/status")).get_json()["authenticated"])

    async def test_2026_12_30_attempts_of_others_do_not_lock_a_known_browser(self) -> None:
        """Mislukte pogingen van anderen sloten het wachtwoord voor het hele huishouden."""
        for n in range(30):
            await self.client_for(self.app).post(
                "/api/auth/password/login", json={"username": "admin", "password": "fout"}, headers={"X-Forwarded-For": f"203.0.113.{n + 1}"}
            )
        login = {"username": "admin", "password": test_users.PASSWORD}
        self.assertEqual((await self.client_for(self.app).post("/api/auth/password/login", json=login, headers=self.AWAY)).status_code, 429)
        self.assertEqual((await self.admin.post("/api/auth/password/login", json=login, headers=self.AWAY)).status_code, 200)
        change = {"username": "admin", "password": "een-nieuw-wachtwoord-9", "currentPassword": test_users.PASSWORD}
        self.assertEqual((await self.admin.post("/api/auth/password", json=change, headers=self.AWAY)).status_code, 200)

    async def test_2026_12_30_only_a_trusted_proxy_sets_the_address(self) -> None:
        """De app nam het adres uit X-Forwarded-For over van iedereen die verbinding maakte."""
        seen: list[tuple[str, str]] = []

        async def inner(scope: Any, receive: Any, send: Any) -> None:
            seen.append((scope["client"][0], scope["scheme"]))

        for peer in ("172.18.0.2", "203.0.113.9"):
            scope = {
                "type": "http",
                "scheme": "http",
                "client": (peer, 1),
                "headers": [(b"x-forwarded-for", b"198.51.100.7"), (b"x-forwarded-proto", b"https")],
            }
            await ForwardedHeaders(inner)(scope, None, None)  # type: ignore[arg-type]
        self.assertEqual(seen, [("198.51.100.7", "https"), ("203.0.113.9", "http")])

    async def test_2026_12_30_a_passkey_login_keeps_its_own_challenge(self) -> None:
        """Elke aanvraag om met een passkey in te loggen verving de uitdaging van de vorige."""
        phone = test_users.FakeAuthenticator()
        await self.add_passkey(phone)
        first, second = self.client_for(self.app), self.client_for(self.app)
        challenges = [
            (await self.post("/api/auth/login/options", client=client)).get_json()["options"]["challenge"] for client in (first, second, second)
        ]
        proof = {"credential": phone.get(challenges[0])}
        self.assertEqual((await self.post("/api/auth/login/verify", proof, first)).status_code, 200)
        self.assertEqual((await self.post("/api/auth/login/verify", proof, second)).status_code, 400, "een uitdaging werkt een keer")
        self.assertEqual((await self.post("/api/auth/login/verify", {"credential": phone.get(challenges[1])}, second)).status_code, 200)

    async def test_2026_12_30_a_passkey_counter_that_goes_back_is_logged(self) -> None:
        """Een teller die terugloopt viel niet op. Inloggen blijft werken, ook met een passkey die altijd 0 meldt."""
        phone = test_users.FakeAuthenticator()
        await self.add_passkey(phone)
        for stored, logged in ((0, 0), (9, 1)):
            with closing(db()) as conn, conn:
                conn.execute("UPDATE passkey_credentials SET sign_count = ?", (stored,))
            challenge = (await self.post("/api/auth/login/options")).get_json()["options"]["challenge"]
            self.assertEqual((await self.post("/api/auth/login/verify", {"credential": phone.get(challenge)})).status_code, 200)
            entries = (await self.admin.get("/api/audit?service=auth")).get_json()["entries"]
            self.assertEqual(len(entries), logged)

    async def test_2026_12_30_deleting_a_passkey_signs_out_the_other_devices(self) -> None:
        """Wie met de verwijderde passkey was ingelogd, bleef ingelogd."""
        phone = test_users.FakeAuthenticator()
        await self.add_passkey(phone)
        other, anna = self.client_for(self.app), await self.join("anna")
        challenge = (await self.post("/api/auth/login/options", client=other)).get_json()["options"]["challenge"]
        await self.post("/api/auth/login/verify", {"credential": phone.get(challenge)}, other)
        self.assertTrue(await self.signed_in(other))
        self.assertEqual((await self.admin.delete(f"/api/auth/credentials/{test_users.b64(phone.credential_id)}")).status_code, 200)
        self.assertEqual([await self.signed_in(client) for client in (self.admin, other, anna)], [True, False, True])

    async def test_2026_12_30_an_older_session_confirms_before_it_adds_a_passkey(self) -> None:
        """Een passkey toevoegen vroeg niets, hoe oud de sessie ook was. Vlak na het inloggen blijft dat zo."""
        self.assertEqual((await self.post("/api/auth/register/options")).status_code, 200)
        token = await auth.create_token("owner", "admin", auth_time=int(auth.utcnow().timestamp()) - 3600)
        self.admin.set_cookie(auth.SESSION_COOKIE_NAME, token)
        self.assertEqual((await self.post("/api/auth/register/options")).status_code, 403)
        confirmed = await self.post("/api/auth/register/options", {"confirm": {"password": test_users.PASSWORD}})
        self.assertEqual(confirmed.status_code, 200)

    async def test_2026_12_30_logging_out_ends_a_bearer_session(self) -> None:
        """Uitloggen met het token in de Authorization-header liet het token geldig."""
        headers = {"Authorization": f"Bearer {await auth.create_token('owner', 'admin')}"}
        client = self.client_for(self.app)
        self.assertTrue((await client.get("/api/auth/status", headers=headers)).get_json()["authenticated"])
        await client.post("/api/auth/logout", json={}, headers=headers)
        self.assertFalse((await client.get("/api/auth/status", headers=headers)).get_json()["authenticated"])

    async def test_2026_12_30_a_refused_passkey_gives_a_clear_message(self) -> None:
        """De melding was de Engelse tekst van de bibliotheek; die staat nu in het log."""
        phone = test_users.FakeAuthenticator(origin="https://elders.example")
        with self.assertLogs("mealieshopper.auth", "WARNING") as seen:
            response = await self.add_passkey(phone)
        self.assertEqual(response.status_code, 400)
        self.assertIn("De passkey is niet geaccepteerd", response.get_json()["error"])
        self.assertNotIn("elders.example", response.text)
        self.assertIn("elders.example", seen.output[0])

    async def test_2026_12_30_registering_apps_makes_room_and_is_logged_in_moderation(self) -> None:
        """Een volle lijst nieuwe AI-apps hield een echte app tegen, en elk geweigerd verzoek kreeg een regel in het auditlog."""
        body = {"client_name": "App", "redirect_uris": ["https://app.example/cb"]}
        for n in range(105):
            headers = {"X-Forwarded-For": f"203.0.113.{n % 10 + 1}"}
            self.assertEqual((await self.client_for(self.app).post("/oauth/register", json=body, headers=headers)).status_code, 201)
        busy = [(await self.client_for(self.app).post("/oauth/register", json=body, headers=self.AWAY)).status_code for _ in range(25)]
        self.assertEqual((busy.count(201), busy.count(429)), (20, 5), "per adres is er wel een grens")
        for _ in range(100):
            await self.client_for(self.app).post("/mcp", json={}, headers=self.AWAY)
        self.assertLessEqual((await self.admin.get("/api/audit?service=mcp")).get_json()["total"], 105)


class FirstRunTest20261230(AuthPasswordTestCase):
    async def test_2026_12_30_a_public_address_needs_the_setup_code(self) -> None:
        """Een nieuwe installatie instellen vraagt vanaf een openbaar adres de installatiecode."""
        body = {"username": "admin", "password": PASSWORD}
        away = await self.new_client().post("/api/auth/password", json=body, headers={"X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(away.status_code, 403)
        home = await self.new_client().post("/api/auth/password", json=body, headers={"X-Forwarded-For": "192.168.1.9"})
        self.assertEqual(home.status_code, 200)


class HardeningWebTest(AppTestCase):
    """Verzoeken van 30 december 2026: de app is voorzichtiger met adressen, koppelingen, foutteksten en links van buiten. De hele
    regels staan in test_hardening_web.py."""

    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        patcher = mock.patch.dict(os.environ, {"MEALIESHOPPER_DATA_DIR": folder.name, "PASSKEY_AUTH_ENABLED": "false"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.client_for(create_app())

    async def test_2026_12_30_an_import_looks_at_the_address_behind_the_name(self) -> None:
        from mealieshopper import mealie, urls

        with (
            mock.patch.object(urls, "_lookup", new_callable=mock.AsyncMock, return_value=["192.168.1.20"], create=True),
            mock.patch.object(mealie, "import_from_url", new_callable=mock.AsyncMock, return_value="soep") as imported,
            mock.patch.object(mealie, "recipe_page_url", new_callable=mock.AsyncMock, return_value=""),
        ):
            reply = await self.client.post("/api/mealie/import", json={"url": "https://recepten.example.org/soep"})
        self.assertEqual(reply.status_code, 400)
        imported.assert_not_called()

    async def test_2026_12_30_ah_is_linked_only_after_starting_in_the_app(self) -> None:
        from mealieshopper import ah

        with mock.patch.object(ah, "exchange_and_store_oauth_code", new_callable=mock.AsyncMock) as exchange:
            for path in ("/api/ah/auth/callback?code=x", "/api/ah/auth/proxy/callback?code=x"):
                self.assertIn("ah_error", (await self.client.get(path)).headers["Location"])
            exchange.assert_not_called()
            await self.client.get("/api/ah/auth/start", headers={"Sec-Fetch-Site": "same-origin"})
            self.assertIn("ah_connected", (await self.client.get("/api/ah/auth/callback?code=x")).headers["Location"])
        exchange.assert_awaited_once()

    async def test_2026_12_30_the_ah_login_pages_are_closed_when_nobody_is_linking(self) -> None:
        with served(httpx.Response(200, text="ok")) as page:
            reply = await self.client.get("/api/ah/auth/proxy/login")
        self.assertEqual((reply.status_code, page.called), (403, False))

    async def test_2026_12_30_a_storage_error_names_no_path(self) -> None:
        failure = PermissionError(13, "Permission denied", "/data/auth.sqlite3")
        with mock.patch.object(auth, "current_user", side_effect=failure):
            reply = await self.client.get("/api/auth/status")
        self.assertEqual((reply.status_code, list(reply.get_json())), (503, ["error"]))
        self.assertNotIn("auth.sqlite3", reply.text)

    async def test_2026_12_30_every_answer_carries_the_browser_headers(self) -> None:
        reply = await self.client.get("/")
        self.assertEqual((reply.headers.get("X-Content-Type-Options"), reply.headers.get("Referrer-Policy")), ("nosniff", "same-origin"))

    @unittest.skipUnless(shutil.which("node"), "Node is niet geïnstalleerd")
    async def test_2026_12_30_a_recipe_link_is_a_web_address(self) -> None:
        script = (Path(__file__).resolve().parents[1] / "static" / "ah_planner.js").read_text(encoding="utf-8")
        found = re.search(r"^function renderAhPlannerOther\(.*?^}$", script, re.S | re.M)
        assert found
        page = (
            f"{SAFE_URL_JS}const t = String; const escapeHtml = String;\n{found.group(0)}\n"
            "const show = (url) => renderAhPlannerOther({ kind: 'product', title: 'Soep', url }, { goes: () => true, menuNote: null });\n"
            "console.log(JSON.stringify([show('javascript:void(0)'), show('https://www.ah.nl/x')]));"
        )
        done = subprocess.run(["node", "-e", page], capture_output=True, text=True, timeout=30, check=True)
        other, web = json.loads(done.stdout)
        self.assertNotIn("<a ", other)
        self.assertIn('href="https://www.ah.nl/x"', web)

    async def test_2026_12_30_the_invitation_says_the_household_shares_the_links(self) -> None:
        self.assertIn('data-i18n="users.invite_shared"', (await self.client.get("/")).text)


class DeploymentTest(test_hardening_deploy.AuthPasswordTestCase):
    """Meldingen van 30 december 2026 over de uitrol: alleen https, `secret.key` en de gebruiker van de container."""

    async def test_2026_12_30_http_can_be_switched_off(self) -> None:
        self.assertEqual((await self.client.get("/api/auth/status")).status_code, 200, "http in het eigen netwerk blijft werken")
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_REQUIRE_HTTPS": "true"}):
            self.assertEqual((await self.setup_password()).status_code, 403)
            self.assertEqual((await self.client.get("/healthz")).status_code, 200)
            reply = await self.client.get("/api/auth/status", headers=test_hardening_deploy.TLS)
            self.assertEqual((reply.status_code, reply.headers["Strict-Transport-Security"]), (200, "max-age=2592000"))

    async def test_2026_12_30_the_rights_of_an_existing_secret_key_are_tightened(self) -> None:
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_AUTH_SECRET": ""}):
            path = auth.data_dir() / "secret.key"
            path.write_text("ab" * 32, encoding="ascii")
            path.chmod(0o644)
            auth._master_secrets.clear()
            self.addCleanup(auth._master_secrets.clear)
            self.assertEqual(await auth.master_secret(), "ab" * 32)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_2026_12_30_the_container_gives_up_root(self) -> None:
        entrypoint = test_hardening_deploy.entrypoint
        with mock.patch.object(entrypoint, "leave_root") as leave, mock.patch.object(entrypoint.os, "execvp") as start:
            start.side_effect = lambda *_: self.assertTrue(leave.called, "voor het starten van de server")
            entrypoint.main(["docker-entrypoint.py", "hypercorn", "run:app"])
        start.assert_called_once()


class OidcUiTest20270102(AppTestCase):
    """Issue #388 (2027-01-02): OIDC ontbrak in het gebruikersoverzicht en de beveiligings- en reset-teksten gingen uit van een passkey."""

    async def test_2027_01_02_user_list_includes_oidc_method(self) -> None:
        from mealieshopper import auth_password, users

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        with (
            mock.patch.dict(os.environ, {"PASSKEY_AUTH_ENABLED": "true", "MEALIESHOPPER_DATA_DIR": tmp.name, "MEALIESHOPPER_AUTH_SECRET": "x"}),
            mock.patch.object(auth_password, "SCRYPT_N", 2**4),
        ):
            app = create_app()
            admin = self.client_for(app)
            self.assertEqual((await admin.post("/api/auth/password", json={"username": "admin", "password": PASSWORD})).status_code, 200)
            await users.create_user("u_oidc", "anna")
            async with auth.connect() as conn:
                await conn.execute(
                    "INSERT INTO oidc_identities (issuer, subject, user_id, created_at) VALUES (?, ?, ?, ?)",
                    ("https://id.example.test", "sub-owner", "owner", "2027-01-02T10:00:00+00:00"),
                )
                await conn.execute(
                    "INSERT INTO oidc_identities (issuer, subject, user_id, created_at) VALUES (?, ?, ?, ?)",
                    ("https://id.example.test", "sub-anna", "u_oidc", "2027-01-02T10:00:00+00:00"),
                )
                await conn.commit()
            listed = {u["username"]: u for u in (await admin.get("/api/users")).get_json()["users"]}
        self.assertTrue(listed["admin"]["oidc"])
        self.assertTrue(listed["anna"]["oidc"])
        self.assertFalse(listed["anna"]["password"])
        self.assertEqual(listed["anna"]["passkeys"], 0)

        if shutil.which("node"):
            users_js = (ROOT / "static" / "users.js").read_text(encoding="utf-8")
            fn = re.search(r"^function userMethods\(.*?^}$", users_js, re.S | re.M).group(0)
            page = (
                f"const t = (key) => key;\n{fn}\n"
                f"console.log(JSON.stringify([userMethods({json.dumps(listed['admin'])}), userMethods({json.dumps(listed['anna'])})]));"
            )
            done = subprocess.run(["node", "-e", page], capture_output=True, text=True, timeout=30, check=True)
            admin_label, anna_label = json.loads(done.stdout)
            self.assertIn("users.method.oidc", admin_label)
            self.assertEqual(anna_label, "users.method.oidc")

    @unittest.skipUnless(shutil.which("node"), "Node is niet geïnstalleerd")
    def test_2027_01_02_security_panel_handles_oidc_only_and_per_user_passkey(self) -> None:
        ob_js = (ROOT / "static" / "onboarding.js").read_text(encoding="utf-8")
        fold = re.search(r"^function applyFold\(.*?^}$", ob_js, re.S | re.M).group(0)
        render = re.search(r"^function renderSecurityPanel\(.*?^}$", ob_js, re.S | re.M).group(0)
        script = f"""
const makeEl = () => ({{
  hidden: false, disabled: false, textContent: "", innerHTML: "", value: "",
  attrs: {{}}, classes: new Set(),
  classList: {{ toggle(name, on) {{ on ? this._el.classes.add(name) : this._el.classes.delete(name); }} }},
  setAttribute(k, v) {{ this.attrs[k] = v; }},
}});
function runCase(authState) {{
  const els = {{}};
  for (const id of ["#security-password-box", "#password-toggle", "#password-body", "#password-badge",
    "#password-intro", "#pw-current-field", "#pw-new-label", "#pw-submit", "#pw-username", "#mfa-intro", "#mfa-panel"]) {{
    const el = makeEl(); el.classList._el = el; els[id] = el;
  }}
  const $ = (sel) => els[sel];
  const t = (key) => key;
  const escapeHtml = String;
  const I18N = {{ apply() {{}}, formatNumber: String }};
  const document = {{ activeElement: null }};
  const state = {{ auth: authState, onboarding: {{ authEnabled: true }}, secFold: {{}} }};
  const ob = {{ mfaBusy: false }};
  {fold}
  {render}
  renderSecurityPanel();
  return {{
    collapsible: !els["#password-toggle"].disabled,
    bodyHidden: els["#password-body"].hidden,
    notNeededHidden: els["#password-badge"].hidden,
    pwIntro: els["#password-intro"].textContent,
    mfaIntro: els["#mfa-intro"].textContent,
  }};
}}
console.log(JSON.stringify({{
  oidcOnly: runCase({{ authenticated: true, enabled: true, passwordConfigured: false, credentialCount: 0, methods: {{ passkey: true, oidc: true }}, oidcIdentities: [{{ issuer: "https://id.example.test" }}] }}),
  otherUserHasPasskey: runCase({{ authenticated: true, enabled: true, passwordConfigured: true, credentialCount: 0, methods: {{ passkey: true }}, oidcIdentities: [] }}),
  ownPasskey: runCase({{ authenticated: true, enabled: true, passwordConfigured: false, credentialCount: 1, methods: {{ passkey: true }}, oidcIdentities: [] }}),
}}));
"""
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=True)
        out = json.loads(done.stdout)
        self.assertEqual(
            out["oidcOnly"],
            {
                "collapsible": True,
                "bodyHidden": True,
                "notNeededHidden": False,
                "pwIntro": "sec.password.intro_oidc",
                "mfaIntro": "sec.mfa.optional_oidc",
            },
        )
        self.assertFalse(out["otherUserHasPasskey"]["collapsible"])
        self.assertFalse(out["otherUserHasPasskey"]["bodyHidden"])
        self.assertEqual(out["ownPasskey"]["pwIntro"], "sec.password.intro_passkey")
        self.assertEqual(out["ownPasskey"]["mfaIntro"], "sec.mfa.optional_note")

    @unittest.skipUnless(shutil.which("node"), "Node is niet geïnstalleerd")
    def test_2027_01_02_factory_reset_does_not_claim_passkey_when_only_oidc_exists(self) -> None:
        sys_js = (ROOT / "static" / "system.js").read_text(encoding="utf-8")
        render = re.search(r"^function renderFactoryReset\(.*?^}$", sys_js, re.S | re.M).group(0)
        script = f"""
function runCase(info) {{
  const els = {{}};
  for (const id of ["#reset-password-field", "#reset-code-field", "#reset-no-restart", "#reset-auth-hint", "#reset-submit"]) {{
    els[id] = {{ hidden: false, disabled: false, textContent: "" }};
  }}
  const $ = (sel) => els[sel];
  const t = (key) => key;
  const factoryResetState = {{ info }};
  {render}
  renderFactoryReset();
  return {{ hint: els["#reset-auth-hint"].textContent, disabled: els["#reset-submit"].disabled }};
}}
console.log(JSON.stringify({{
  oidcOnly: runCase({{ authRequired: true, restart: true, methods: {{ password: false, mfa: false, passkey: false }} }}),
  passkey: runCase({{ authRequired: true, restart: true, methods: {{ password: false, mfa: false, passkey: true }} }}),
  open: runCase({{ authRequired: false, restart: true, methods: {{ password: false, mfa: false, passkey: false }} }}),
}}));
"""
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=True)
        out = json.loads(done.stdout)
        self.assertEqual(out["oidcOnly"], {"hint": "system.reset_auth_local_required", "disabled": True})
        self.assertEqual(out["passkey"], {"hint": "system.reset_auth_passkey", "disabled": False})
        self.assertEqual(out["open"], {"hint": "system.reset_auth_none", "disabled": False})
