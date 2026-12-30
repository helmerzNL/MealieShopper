"""Het Jumbo-mandje in het tabblad Mandje (static/jumbo.js, #367): de melding dat je een open bestelling aanpast, je open
bestellingen met de knop Aanpassen, en de melding na het toevoegen als het in een open bestelling terechtkwam.

De functies draaien hier echt, in Node, met eenvoudige vervangers voor de hulpfuncties uit app.js. Zonder Node slaan de tests over.
"""

import json
import shutil
import unittest
from pathlib import Path

from test_shopping_js import function_source, run_node

ROOT = Path(__file__).resolve().parents[1]
JUMBO_JS = (ROOT / "static" / "jumbo.js").read_text(encoding="utf-8")

# Vervangers: t() geeft de sleutel met de parameters terug, zodat de test ziet welke tekst er staat.
STUBS = """
const t = (key, params) => key + (params ? JSON.stringify(params) : "");
const escapeHtml = (value) => String(value ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const formatPrice = (value) => `EUR ${Number(value).toFixed(2)}`;
const dayLabel = (value) => (/^\\d{4}-\\d{2}-\\d{2}$/.test(String(value || "")) ? `dag ${value}` : "");
const basketStats = (rows) => rows.filter(([, value]) => value).map(([label, value]) => `${label}=${value}`).join(";");
const I18N = { formatNumber: (value) => String(value) };
const basketState = { store: "jumbo" };
const box = { innerHTML: "", querySelectorAll: () => [] };
const $ = (selector) => (selector === "#basket-content" ? box : null);
const jumboBasket = { cart: null, openOrders: [], note: "" };
"""

OPEN = [
    {"id": "7", "deliveryDate": "2027-01-04", "shoppingType": "HOME_DELIVERY", "total": 61.2},
    {"id": "8", "deliveryDate": "kapot", "shoppingType": "IETS_NIEUWS", "total": None},
]


@unittest.skipUnless(shutil.which("node"), "Node is niet geïnstalleerd")
class JumboBasketTest(unittest.TestCase):
    def render(self, cart, open_orders, note=""):
        names = ("jumboOpenOrdersHtml", "renderJumboBasket", "jumboAmendNote")
        scenario = f"""
        Object.assign(jumboBasket, {{ cart: {json.dumps(cart)}, openOrders: {json.dumps(open_orders)}, note: {json.dumps(note)} }});
        renderJumboBasket();
        console.log(JSON.stringify(box.innerHTML));
        """
        return run_node(self, [STUBS, *(function_source(JUMBO_JS, name) for name in names), scenario])

    def test_the_normal_basket_lists_open_orders_with_a_change_button(self):
        html = self.render({"items": [{"title": "Melk", "quantity": 2, "price": 3.0}], "totalPrice": 3.0, "amendOrderId": None}, OPEN[:1])
        self.assertNotIn("jumbo.amend.banner", html)
        self.assertIn("basket.jumbo_hint", html)
        self.assertIn('data-jumbo-amend="7">jumbo.open.amend</button>', html)
        self.assertIn("dag 2027-01-04 \u00b7 jumbo.open.delivery", html)
        self.assertIn("EUR 61.20", html)
        self.assertIn("jumbo.open.hint<", html)

    def test_while_changing_an_order_the_basket_says_which_and_other_orders_wait(self):
        html = self.render({"items": [], "amendOrderId": "7"}, OPEN, note="jumbo.open.started")
        self.assertIn("jumbo.amend.banner{&quot;order&quot;:&quot;7&quot;}", html)  # de tekst gaat door escapeHtml
        self.assertIn("jumbo.amend.empty", html)
        self.assertIn("jumbo.amend.hint", html)
        self.assertIn("jumbo.open.started", html)
        self.assertIn("jumbo.open.amending", html)
        self.assertNotIn('data-jumbo-amend="7"', html)  # de bestelling die je aanpast heeft geen knop meer
        self.assertIn('data-jumbo-amend="8" disabled', html)  # een tweede tegelijk kan niet
        self.assertIn("jumbo.open.hint_amending", html)

    def test_an_order_without_a_readable_date_or_known_type_still_shows(self):
        html = self.render({"items": [], "amendOrderId": None}, OPEN[1:])
        self.assertIn("orders.order_title{&quot;id&quot;:&quot;8&quot;}", html)
        self.assertNotIn("IETS_NIEUWS", html)

    def test_without_open_orders_there_is_no_section(self):
        html = self.render({"items": [], "amendOrderId": None}, [])
        self.assertNotIn("jumbo.open.title", html)
        self.assertIn("basket.jumbo_empty", html)

    def test_the_note_after_adding_names_the_order_only_when_there_is_one(self):
        scenario = 'console.log(JSON.stringify([jumboAmendNote(""), jumboAmendNote(null), jumboAmendNote("7")]));'
        out = run_node(self, [STUBS, function_source(JUMBO_JS, "jumboAmendNote"), scenario])
        self.assertEqual(out, ["", "", 'jumbo.amend.added{"order":"7"}'])


if __name__ == "__main__":
    unittest.main()
