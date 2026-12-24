import asyncio
import base64
import gzip
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from unittest import mock

from PIL import Image
from werkzeug.exceptions import RequestTimeout

os.environ["PASSKEY_AUTH_ENABLED"] = "false"

from helpers import AppClient, ReadResponse, db, run_aside  # noqa: E402

from mealieshopper import (  # noqa: E402
    ah_price_index,
    audit,
    auth,
    auth_password,
    backup,
    drinks,
    factory_reset,
    image_cache,
    loose_names,
    mealie,
    mealie_images,
    oauth,
    offer_history_index,
    offers,
    price_archive,
    price_history_index,
    prices,
    profile,
    push,
    recipe_nutrition,
    shared_links,
    tasks,
    uploads,
)
from mealieshopper.app import create_app  # noqa: E402
from mealieshopper.response_cache import ResponseCache

if TYPE_CHECKING:  # niet bij de import: pytest zou TestAppProtocol voor een testklasse aanzien
    from quart.typing import TestAppProtocol

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_3131 = ROOT / "tests" / "fixtures" / "backup-3.13.1.json"
PASSWORD = "koffie-met-melk-42"
ANNA = "een-heel-ander-wachtwoord"
PASSPHRASE = "een lange zin voor het bestand"
PNG = b"\x89PNG\r\n\x1a\n" + b"avatar" * 5


def product_image(n: int) -> dict:
    """Een echte, kleine afbeelding voor `product_images`, met de waarden die eruit volgen (die rekent het terugzetten opnieuw uit)."""
    out = io.BytesIO()
    Image.new("RGB", (4 + n, 3), (n * 40, 120, 200)).save(out, "PNG")
    data = out.getvalue()
    return {"data": data, "digest": hashlib.sha256(data).hexdigest(), "content_type": "image/png", "width": 4 + n, "height": 3}


SINGLETONS = {"ah_basket", "ah_saved_recipes_meta", "offer_recipes_meta", "offers_schedule"}  # CHECK (id = 1)
SECRETS = {
    mealie.SECRET_URL: "http://mealie.test:9000",
    mealie.SECRET_TOKEN: "MEALIE-TOKEN-12345678",
    "AH_REFRESH_TOKEN": "AH-REFRESH-98765432",
    "PICNIC_AUTH_KEY": "PICNIC-KEY-abcdefgh",
    "JUMBO_REFRESH_TOKEN": "JUMBO-REFRESH-zyxwvuts",
    "CRISP_CLIENT_ID": "CRISPclientID1234567",
    "CRISP_COUNTRY": "nl",
    "AI_ANTHROPIC_KEY": "sk-ant-0000000000000000000000",
    "AI_OPENAI_KEY": "sk-openai-111111111111111111",
}


async def chunks(data: bytes, size: int) -> AsyncIterator[bytes]:
    """Het lichaam van een upload in stukken, zoals `request.body` het aanlevert."""
    for start in range(0, len(data), size):
        yield data[start : start + size]


class BackupCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.data = self.new_data_dir()
        auth.forget_runtime_state()
        self.addCleanup(auth.forget_runtime_state)
        for patch in (
            mock.patch.object(auth_password, "SCRYPT_N", 2**4),
            mock.patch.object(backup, "SCRYPT_N", 2**14),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.app = create_app()

    async def asyncSetUp(self) -> None:
        # Wat `async with app.test_app()` (de fixture `client`) doet, verdeeld over het begin en het opruimen van de test.
        self.test_app: TestAppProtocol = self.app.test_app()
        await self.test_app.startup()
        self.addAsyncCleanup(self.test_app.shutdown)
        self.admin = self.new_client()
        await self.admin.post("/api/auth/password", json={"username": "admin", "password": PASSWORD})

    def new_client(self) -> AppClient:
        return AppClient(self.test_app.test_client())

    def new_data_dir(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"PASSKEY_AUTH_ENABLED": "true", "MEALIESHOPPER_DATA_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MEALIESHOPPER_AUTH_SECRET", None)
        os.environ.pop("JWT_SECRET", None)
        return Path(tmp.name)

    # --- gegevens ---

    def connect(self) -> sqlite3.Connection:
        run_aside(backup.ensure_schemas())  # ook vanuit een async test: in een eigen loop
        conn = sqlite3.connect(auth.db_path())
        conn.row_factory = sqlite3.Row
        return conn

    def seed(self):
        """Twee rijen in elke tabel met gegevens, met waarden naar het type van de kolom."""
        with closing(self.connect()) as conn, conn:
            for table in backup.DATA_TABLES:
                columns = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
                for n in (1, 2):
                    if table in SINGLETONS and n == 2:
                        continue
                    values = {}
                    for index, column in enumerate(columns):
                        name, kind = column["name"], column["type"].upper()
                        if table in SINGLETONS and name == "id":
                            values[name] = 1
                        elif table in backup.USER_TABLES and name == "user_id":  # het profiel, en wat het weekmenu onthoudt
                            values[name] = "owner" if n == 1 else "ghost"
                        elif table == "user_profiles" and name == "avatar":
                            values[name] = PNG
                        elif table == "user_profiles" and name == "avatar_type":
                            values[name] = "image/png"
                        elif table == "product_images" and name in product_image(n):
                            values[name] = product_image(n)[name]
                        elif kind == "INTEGER":
                            values[name] = n * 10 + index
                        elif kind == "REAL":
                            values[name] = n + 0.25
                        elif kind == "BLOB":
                            values[name] = bytes([n, index, 255])
                        else:
                            values[name] = f"{table}.{name}.{n} é€"
                    names = list(values)
                    conn.execute(
                        f'INSERT INTO "{table}" ({", ".join(chr(34) + x + chr(34) for x in names)}) VALUES ({", ".join("?" for _ in names)})',
                        [values[x] for x in names],
                    )

    def snapshot(self) -> dict[str, list[tuple]]:
        with closing(self.connect()) as conn:
            return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')] for table in backup.DATA_TABLES}

    def settings(self) -> dict[str, str]:
        with closing(self.connect()) as conn:
            return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM app_settings")}

    def wipe(self):
        with closing(self.connect()) as conn, conn:
            for table in backup.DATA_TABLES:
                conn.execute(f'DELETE FROM "{table}"')

    def junk(self):
        with closing(self.connect()) as conn, conn:
            conn.execute("INSERT INTO offers_meta (store, synced_at) VALUES ('junk', 'nu')")
            conn.execute("INSERT INTO ah_lists (id, name, synced_at) VALUES ('junk', 'Rommel', 'nu')")

    # --- aanroepen ---

    async def make(self, client: AppClient | None = None, **body: Any) -> tuple[ReadResponse, bytes]:
        body.setdefault("links", False)
        response = await (client or self.admin).post("/api/backup", json=body)
        return response, response.get_data()

    async def stage(self, data: bytes, client: AppClient | None = None) -> ReadResponse:
        # Quart zet zelf geen Content-Length bij een testverzoek, een browser wel: de route leest hem.
        headers = {"Content-Type": "application/octet-stream", **({"Content-Length": str(len(data))} if data else {})}
        return await (client or self.admin).post("/api/backup/stage", data=data, headers=headers)

    async def start(self, token: str, passphrase: str = "", client: AppClient | None = None) -> ReadResponse:
        return await (client or self.admin).post("/api/backup/jobs", json={"token": token, "passphrase": passphrase})

    async def upload(self, data: bytes, chunk: int = 1000, client: AppClient | None = None) -> tuple[str, ReadResponse]:
        """Zoals het scherm (static/upload.js): beginnen, stukken achter elkaar en dan laten controleren."""
        client = client or self.admin
        with mock.patch.object(uploads, "CHUNK_BYTES", chunk):
            begun = await client.post("/api/backup/uploads", json={"size": len(data)})
            self.assertEqual(begun.status_code, 200, begun.get_json())
            token = begun.get_json()["token"]
            self.assertEqual(begun.get_json()["chunkBytes"], chunk)
            for offset in range(0, len(data), chunk):
                sent = await client.put(
                    f"/api/backup/uploads/{token}?offset={offset}", data=data[offset : offset + chunk], content_type="application/octet-stream"
                )
                self.assertEqual(sent.get_json(), {"received": min(offset + chunk, len(data))})
        return token, await client.post(f"/api/backup/uploads/{token}/stage", json={"size": len(data)})

    async def latest(self, client: AppClient | None = None) -> dict[str, Any] | None:
        return (await (client or self.admin).get("/api/backup/jobs/latest")).get_json()["job"]

    async def current(self) -> dict[str, Any]:
        """De klus die `latest` noemt. De test faalt als er geen is."""
        job = await self.latest()
        if job is None:
            self.fail("er is geen klus")
        return job

    async def wait(self, client: AppClient | None = None, seconds: float = 20) -> dict[str, Any]:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            job = await self.latest(client)
            if job and job["status"] != "running":
                return job
            await asyncio.sleep(0.05)
        self.fail("de klus is niet klaar gekomen")

    async def restore(self, data: bytes, passphrase: str = "", client: AppClient | None = None) -> dict[str, Any]:
        staged = await self.stage(data, client)
        self.assertEqual(staged.status_code, 200, staged.get_json())
        started = await self.start(staged.get_json()["token"], passphrase, client)
        self.assertEqual(started.status_code, 202, started.get_json())
        return await self.wait(client)

    @staticmethod
    def unpacked(data: bytes) -> bytes:
        """De JSON in een back-up zoals de download hem geeft (gzip); een gewoon JSON-bestand blijft zoals het is."""
        return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data

    def document(self, data: bytes) -> dict[str, Any]:
        return json.loads(self.unpacked(data))

    def tweak(self, data: bytes, change: Callable[[dict[str, Any]], Any]) -> bytes:
        """Een bewerkte kopie van een back-up, weer ingepakt zoals de download: wat het scherm uploadt."""
        document = self.document(data)
        change(document)
        return gzip.compress(json.dumps(document).encode("utf-8"))

    def staged_files(self) -> list[str]:
        return sorted(path.name for path in self.data.glob(".restore-*"))

    async def wait_until_staged(self, size: int, timeout: float = 5) -> None:
        """Wacht tot er een bestand van een upload naar /api/backup/stage staat met minstens `size` bytes op schijf."""
        deadline: float = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(path.stat().st_size >= size for path in self.data.glob(".restore-*")):
                return
            await asyncio.sleep(0.001)
        self.fail(f"na {timeout} s staan er nog geen {size} bytes van de upload op schijf")

    def gate_after_checking(self) -> tuple[threading.Event, threading.Event]:
        """Houdt de klus vast na de controle van de rijen (in zijn thread), tot de test `release` zet.

        Alleen de klus geeft een voortgangsfunctie mee: het klaarzetten van een bestand loopt er ongehinderd langs.
        """
        entered, release = threading.Event(), threading.Event()
        original = backup.check_rows

        def gated(plan: backup.Plan, progress: Callable[[int, int], None] | None = None) -> Any:
            prepared = original(plan, progress)
            if progress is not None:
                entered.set()
                release.wait(10)
            return prepared

        patch = mock.patch.object(backup, "check_rows", gated)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(release.set)  # loopt voor het sluiten van de app: de thread blijft nooit hangen
        return entered, release


class ClassificationTest(BackupCase):
    @staticmethod
    async def oauth_schema() -> None:
        async with oauth._connect():  # oauth en mealie_images maken hun tabellen bij de eerste verbinding
            pass
        async with mealie_images._connect():
            pass
        async with recipe_nutrition._connect():
            pass
        async with push._connect():  # de push van de kooktimers (issue #311): bewust niet in de back-up
            pass

    async def test_every_table_is_either_in_the_backup_or_left_out_on_purpose(self) -> None:
        # Een nieuwe tabel met gegevens hoort in de back-up (DATA_TABLES) en in de round-trip-test: dit is de herinnering.
        await backup.ensure_schemas()
        from mealieshopper import price_archive_sync

        await price_archive_sync.ensure_schema()
        with closing(db(audit)):
            pass
        async with image_cache._connect():
            pass
        await self.oauth_schema()
        async with price_archive._ajobs_connect():
            pass
        async with ah_price_index._connect():  # de stand van de ronde langs de prijsindex: bewust niet in de back-up
            pass
        with closing(self.connect()) as conn:
            tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertEqual(tables - set(backup.DATA_TABLES) - backup.EXCLUDED_TABLES, set(), "een tabel is niet ingedeeld")
        self.assertEqual(set(backup.DATA_TABLES) & backup.EXCLUDED_TABLES, set())
        self.assertEqual((set(backup.DATA_TABLES) | backup.EXCLUDED_TABLES) - tables - {"backup_jobs"}, set(), "een ingedeelde tabel bestaat niet")

    def test_nothing_that_unlocks_the_app_is_in_the_list(self) -> None:
        for table in (
            "users",
            "passkey_credentials",
            "password_credentials",
            "mfa_totp",
            "mfa_recovery_codes",
            "invites",
            "oidc_identities",
            "oidc_flows",
            "oauth_tokens",
            "oauth_codes",
            "login_attempts",
        ):
            self.assertNotIn(table, backup.DATA_TABLES)

    def test_push_subscriptions_stay_with_their_browser(self) -> None:
        # Een abonnement hoort bij een browser en bij de VAPID-sleutel van deze installatie (issue #311); geen van beide gaat mee.
        self.assertTrue({"push_subscriptions", "cook_timers"} <= backup.EXCLUDED_TABLES)
        self.assertNotIn(push.SETTING_VAPID_KEY, backup.SECRET_KEYS)
        self.assertNotIn(push.SETTING_VAPID_KEY, backup.PLAIN_SETTINGS)

    async def test_oidc_login_data_is_excluded_and_restore_leaves_it_untouched(self) -> None:
        from mealieshopper import oidc

        await auth.set_setting(oidc.SETTING_CONFIG, '{"enabled": false, "clientId": "local-client"}')
        await auth.set_secret(oidc.SETTING_SECRET, "oidc-secret-not-for-export")
        async with auth.connect() as conn:
            await conn.execute(
                "INSERT INTO oidc_identities (issuer, subject, user_id, created_at) VALUES (?, ?, ?, ?)",
                ("https://id.example.test", "local-subject", auth.OWNER_ID, auth.utcnow().isoformat()),
            )
            await conn.commit()
        response, data = await self.make()
        self.assertEqual(response.status_code, 200)
        document = self.document(data)
        self.assertNotIn("oidc_identities", document["tables"])
        self.assertNotIn("oidc_flows", document["tables"])
        for key in (oidc.SETTING_CONFIG, oidc.SETTING_SECRET):
            self.assertNotIn(key, document["settings"])
            self.assertNotIn(key, backup.SECRET_KEYS)
        self.assertNotIn("oidc-secret-not-for-export", self.unpacked(data).decode())
        self.assertEqual((await self.restore(data))["status"], "done")
        self.assertEqual(await auth.get_secret(oidc.SETTING_SECRET), "oidc-secret-not-for-export")
        self.assertEqual(await auth.get_setting(oidc.SETTING_CONFIG), '{"enabled": false, "clientId": "local-client"}')
        self.assertEqual([item["issuer"] for item in await oidc.identities(auth.OWNER_ID)], ["https://id.example.test"])

    def test_every_stored_link_is_known(self) -> None:
        source = (ROOT / "mealieshopper" / "ah.py").read_text(encoding="utf-8")
        self.assertIn('"AH_REFRESH_TOKEN"', source)
        self.assertEqual(set(backup.SECRET_KEYS), set(SECRETS))
        self.assertTrue(set(backup.PLAIN_SETTINGS).isdisjoint(backup.SECRET_KEYS))
        for key in ("AUTH_MODE", "SESSION_EPOCH", "ONBOARDING_ACTIVE", "ONBOARDING_DONE", "PUBLIC_BASE_URL"):
            self.assertNotIn(key, backup.PLAIN_SETTINGS)


class RoundTripTest(BackupCase):
    async def test_public_observed_prices_keep_their_classification_and_provenance(self) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO price_observations (store, product_id, day, source, title, unit_size, url, price, seen_at) "
                "VALUES ('picnic', 'milk', '2024-01-02', 'public_observed_unknown', 'Milk', '1 l', 'https://example.org/archive', 1.29, '2024-01-02')"
            )
        response, data = await self.make()
        self.assertEqual(response.status_code, 200)
        self.wipe()
        self.assertEqual((await self.restore(data))["status"], "done")
        product: dict = (await prices.history("picnic", product="milk"))["products"][0]
        self.assertEqual(
            product["observed"],
            [
                {
                    "date": "2024-01-02",
                    "price": 1.29,
                    "unitSize": "1 l",
                    "sourceUrl": "https://example.org/archive",
                }
            ],
        )
        self.assertEqual(product["regular"], [])
        self.assertIsNone(product["regularPrice"])

    async def test_a_rejected_shared_link_comes_back_with_a_restore(self) -> None:
        # Klopt niet (shared_links.py) is werk van de gebruiker: zonder de back-up wijst de gedeelde lijst na een herstel weer naar het oude product.
        self.assertIn("shared_link_rejections", backup.DATA_TABLES)
        await backup.ensure_schemas()
        cherries = {
            shared_links.name_keys.key("AH Doosjevol kersen"): shared_links.SharedLink("ah doosjevol kersen", "1234", "AH Doosje met kersen", "250 g")
        }
        with mock.patch.object(shared_links, "load", return_value=cherries):
            self.assertTrue(await shared_links.reject("ah", "AH Doosjevol kersen", "1234"))
            response, data = await self.make()
            self.assertEqual(response.status_code, 200)
            self.wipe()
            self.assertEqual((await self.restore(data))["status"], "done")
            self.assertFalse(await shared_links.reject("ah", "AH Doosjevol kersen", "1234"), "de afwijzing was er al")

    async def test_a_rejected_loose_name_comes_back_with_a_restore(self) -> None:
        # "Geen van deze" (loose_names.py) is werk van de gebruiker: zonder de back-up zou de ronde de naam na een herstel weer opzoeken.
        self.assertIn("loose_names", backup.DATA_TABLES)
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO loose_names (store, key, name, checked_at, outcome, candidates, proposal) "
                "VALUES ('jumbo', '~kersen', 'Jumbo Kersen', '2026-11-11T01:00:00+00:00', 'candidates', '[]', NULL)"
            )
        self.assertTrue(await loose_names.reject("jumbo", "~kersen"))
        response, data = await self.make()
        self.assertEqual(response.status_code, 200)
        self.wipe()
        self.assertEqual((await self.restore(data))["status"], "done")
        self.assertFalse(await loose_names.reject("jumbo", "~kersen"), "de afwijzing was er al")
        self.assertTrue(await loose_names.restore("jumbo", "~kersen"))

    async def test_a_chosen_drink_comes_back_with_a_restore(self) -> None:
        # De drank die je zelf bij een recept koos (drinks.py, issue #369) is werk van de gebruiker: zonder de back-up valt het recept
        # na een herstel terug op de regel. Aan of uit (en wijn en bier) zijn gewone instellingen en gaan ook mee.
        self.assertIn("drink_styles", backup.DATA_TABLES)
        self.assertEqual(backup.PARTS["drinks"], ("drink_styles",))
        await backup.ensure_schemas()
        await auth.set_setting(drinks.SETTING_ENABLED, "1")
        await drinks.set_style("pasta-pesto", "red_light", user="admin")
        response, data = await self.make()
        self.assertEqual(response.status_code, 200)
        self.wipe()
        await auth.set_setting(drinks.SETTING_ENABLED, "0")
        self.assertEqual(await drinks._saved(), {})
        self.assertEqual((await self.restore(data))["status"], "done")
        saved = (await drinks._saved())["pasta-pesto"]
        self.assertEqual((saved["style"], saved["alcohol_free"], saved["source"]), ("red_light", drinks.PAIR["red_light"], "user"))
        self.assertTrue(await drinks.enabled())

    async def test_the_offer_history_read_model_is_rebuilt_by_a_restore(self) -> None:
        # Het leesmodel van de aanbiedingsgeschiedenis (offer_history_index.py) is afgeleid: niet in de back-up, wel opnieuw
        # opgebouwd in de transactie van het terugzetten, zodat de eerste pagina daarna niet alles hoeft bij te werken.
        self.assertLessEqual(set(offer_history_index.TABLES), backup.EXCLUDED_TABLES)
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO offer_history (store, product_id, title, first_seen, last_seen) "
                "VALUES ('ah', '1', 'Kaas', '2026-10-01T05:00:00+00:00', '2026-10-02T05:00:00+00:00')"
            )
        self.assertEqual((await offers.history("ah"))["total"], 1)
        response, data = await self.make()
        self.assertEqual(response.status_code, 200)
        self.wipe()
        self.assertEqual((await offers.history("ah"))["total"], 0)
        self.assertEqual((await self.restore(data))["status"], "done")
        with closing(self.connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM offer_history_stale").fetchone()[0], 0, "niets meer gemarkeerd")
            self.assertEqual([tuple(row) for row in conn.execute("SELECT product_id, title FROM offer_history_products")], [("1", "Kaas")])
        self.assertEqual((await offers.history("ah"))["products"][0]["title"], "Kaas")

    async def test_the_read_model_of_the_price_history_is_left_out(self) -> None:
        # Het leesmodel van de prijsgeschiedenis (price_history_index.py) is afgeleid: de eerste aanvraag maakt de tabellen aan,
        # en een teruggezette database krijgt een nieuw token in catalogue_versions, zodat het opnieuw wordt opgebouwd.
        await prices.history("ah")
        self.assertLessEqual(set(price_history_index.TABLES), backup.EXCLUDED_TABLES)

    async def test_the_change_tracking_of_the_shared_read_model_is_left_out(self) -> None:
        # De wachtrij van het leesmodel van de gedeelde prijzen en wat het koppelen van de bonregels las (shared_price_dirty.py) zijn
        # afgeleid: niet in de back-up. Een teruggezette database krijgt een nieuw token in catalogue_versions, en dan bouwt het
        # leesmodel opnieuw op, zonder rijen van de oude database.
        from mealieshopper import shared_price_dirty, shared_price_overlay

        self.assertLessEqual(set(shared_price_dirty.TABLES), set(shared_price_overlay.TABLES))
        self.assertLessEqual(set(shared_price_dirty.TABLES), backup.EXCLUDED_TABLES)

    async def test_restoring_a_backup_drops_the_cached_catalogue_and_list(self) -> None:
        # Review Focus 4 van taak 9: na het terugzetten staat er niets van de oude database meer in het geheugen.
        self.assertIn("catalogue_versions", backup.EXCLUDED_TABLES)
        listed: ReadResponse = await self.admin.get("/api/offers?store=ah")
        self.assertEqual(listed.status_code, 200)
        await prices.warm_catalogues(["ah"])
        cache: ResponseCache = self.app.extensions["mealieshopper_offers_cache"]
        self.assertTrue(prices._CATALOGUES)
        self.assertTrue(cache._entries)
        with closing(self.connect()) as conn:
            token: str = conn.execute("SELECT token FROM catalogue_versions WHERE store = 'ah'").fetchone()[0]
        response: ReadResponse
        data: bytes
        response, data = await self.make()
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.restore(data))["status"], "done")
        self.assertEqual(prices._CATALOGUES, {})
        self.assertEqual(dict(cache._entries), {})
        again: ReadResponse = await self.admin.get("/api/offers?store=ah", headers={"If-None-Match": listed.headers["ETag"]})
        self.assertEqual(again.status_code, 200, "een nieuwe ETag na het terugzetten")
        with closing(self.connect()) as conn:
            self.assertNotEqual(conn.execute("SELECT token FROM catalogue_versions WHERE store = 'ah'").fetchone()[0], token)

    async def test_everything_comes_back_with_its_links(self) -> None:
        self.seed()
        for key, value in SECRETS.items():
            await auth.set_secret(key, value)
        await auth.set_setting("AI_PROVIDER", "anthropic")
        await auth.set_setting("MCP_ENABLED", "0")
        await auth.set_setting("WEEK_START", "6")
        before = self.snapshot()
        self.assertTrue(all(before[table] for table in backup.DATA_TABLES))
        response, data = await self.make(links=True, passphrase=PASSPHRASE)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertEqual(int(response.headers["Content-Length"]), len(data))
        self.assertIn("X-Backup-Seconds", response.headers)

        self.wipe()
        self.junk()
        for key in SECRETS:
            await auth.delete_secret(key)
        await auth.set_setting("AI_PROVIDER", "openai")
        await auth.set_setting("WEEK_START", "")

        job = await self.restore(data, PASSPHRASE)
        self.assertEqual(job["status"], "done", job)
        self.assertIsNone(job["error"])
        expected = dict(before)
        for table in backup.USER_TABLES:  # "ghost" bestaat hier niet: zijn profiel, keuzes en voorraadkast gaan niet terug
            expected[table] = [row for row in before[table] if row[0] == "owner"]
        self.assertEqual(self.snapshot(), expected)
        self.assertEqual(job["summary"]["skippedProfiles"], 1)
        self.assertEqual(sorted(job["summary"]["links"]), ["ah", "ai_anthropic", "ai_openai", "crisp", "jumbo", "mealie", "picnic"])
        for key, value in SECRETS.items():
            self.assertEqual(await auth.get_secret(key), value, key)
        self.assertEqual(await auth.get_setting("AI_PROVIDER"), "anthropic")
        self.assertEqual(await auth.get_setting("MCP_ENABLED"), "0")
        self.assertEqual(await auth.get_setting("WEEK_START"), "6", "de eerste dag van de week gaat mee terug")
        self.assertEqual((await self.admin.get("/api/backup/jobs/latest")).get_json()["job"]["status"], "done")  # nog niet weggeklikt

    async def test_the_links_work_on_another_server_with_another_secret_key(self) -> None:
        for key, value in SECRETS.items():
            await auth.set_secret(key, value)
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        old_secret = (self.data / "secret.key").read_text()

        self.new_data_dir()
        auth.forget_runtime_state()
        newcomer = self.new_client()
        await newcomer.post("/api/auth/password", json={"username": "nieuw", "password": PASSWORD})
        job = await self.restore(data, PASSPHRASE, newcomer)
        self.assertEqual(job["status"], "done", job)
        self.assertNotEqual((self.data_dir() / "secret.key").read_text(), old_secret)
        for key, value in SECRETS.items():
            self.assertEqual(await auth.get_secret(key), value, key)
        self.assertEqual(await mealie.mealie_token(), SECRETS[mealie.SECRET_TOKEN])
        self.assertNotIn(SECRETS[mealie.SECRET_TOKEN], self.settings()[mealie.SECRET_TOKEN])  # opgeslagen met de sleutel van deze server

    def data_dir(self) -> Path:
        return auth.data_dir()

    async def test_a_backup_without_links_leaves_the_links_as_they_are(self) -> None:
        self.seed()
        _, data = await self.make(links=False)
        for key, value in SECRETS.items():
            await auth.set_secret(key, value)
        self.wipe()
        job = await self.restore(data)
        self.assertEqual(job["status"], "done", job)
        self.assertTrue(job["summary"]["linksKept"])
        self.assertEqual(await auth.get_secret(mealie.SECRET_TOKEN), SECRETS[mealie.SECRET_TOKEN])

    async def test_a_backup_with_links_replaces_the_links_that_are_there(self) -> None:
        await auth.set_secret("PICNIC_AUTH_KEY", "PICNIC-KEY-abcdefgh")
        _, data = await self.make(links=True, passphrase=PASSPHRASE)  # alleen Picnic zit erin
        await auth.set_secret("JUMBO_REFRESH_TOKEN", "JUMBO-REFRESH-zyxwvuts")
        self.assertEqual((await self.restore(data, PASSPHRASE))["status"], "done")
        self.assertEqual(await auth.get_secret("PICNIC_AUTH_KEY"), "PICNIC-KEY-abcdefgh")
        self.assertEqual(await auth.get_secret("JUMBO_REFRESH_TOKEN"), "")

    async def test_numbers_carry_on_after_a_restore(self) -> None:
        self.seed()
        _, data = await self.make()
        await self.restore(data)
        with closing(self.connect()) as conn, conn:
            top = conn.execute("SELECT MAX(id) FROM offer_history").fetchone()[0]
            conn.execute("INSERT INTO offer_history (store, product_id, title, first_seen, last_seen) VALUES ('ah', 'x', 'y', 'a', 'b')")
            self.assertGreater(conn.execute("SELECT MAX(id) FROM offer_history").fetchone()[0], top)

    async def test_a_section_that_is_missing_comes_back_empty(self) -> None:
        # Een bestand van vóór een tabel bestond, heeft die sectie niet: de tabel is na het terugzetten leeg.
        self.seed()
        _, data = await self.make()
        older = self.tweak(data, lambda doc: doc["tables"].pop("offer_history"))
        self.assertEqual((await self.restore(older))["status"], "done")
        after = self.snapshot()
        self.assertEqual(after["offer_history"], [])
        self.assertTrue(after["offers"] and after["ah_orders"])

    async def test_a_restore_replaces_what_is_there(self) -> None:
        self.seed()
        _, data = await self.make()
        self.junk()
        self.assertEqual((await self.restore(data))["status"], "done")
        with closing(self.connect()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM ah_lists WHERE id = 'junk'").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM offers_meta WHERE store = 'junk'").fetchone())

    async def test_the_login_of_the_app_is_not_touched(self) -> None:
        self.seed()
        _, data = await self.make()
        with closing(self.connect()) as conn:
            before = (
                [tuple(r) for r in conn.execute("SELECT id, username FROM users")],
                conn.execute("SELECT password_hash FROM password_credentials").fetchall(),
            )
        self.assertEqual((await self.restore(data))["status"], "done")
        with closing(self.connect()) as conn:
            after = (
                [tuple(r) for r in conn.execute("SELECT id, username FROM users")],
                conn.execute("SELECT password_hash FROM password_credentials").fetchall(),
            )
        self.assertEqual([tuple(r) for r in after[1]], [tuple(r) for r in before[1]])
        self.assertEqual(after[0], before[0])
        self.assertEqual((await self.admin.get("/api/backup")).status_code, 200)  # de sessie werkt nog


class FileContentTest(BackupCase):
    async def test_the_file_holds_nothing_that_unlocks_the_app(self) -> None:
        self.seed()
        for key, value in SECRETS.items():
            await auth.set_secret(key, value)
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO passkey_credentials (id, user_id, public_key, credential_name, created_at) VALUES ('CRED-ID-777', 'owner', ?, 'telefoon', 'nu')",
                (b"PUBLIC-KEY-777",),
            )
            conn.execute("INSERT INTO mfa_recovery_codes (code_hash, user_id, created_at) VALUES ('RECOVERY-HASH-777', 'owner', 'nu')")
            conn.execute("INSERT INTO mfa_totp (user_id, secret, confirmed, created_at) VALUES ('owner', 'TOTP-SECRET-777', 1, 'nu')")
            conn.execute(
                "INSERT INTO invites (id, token_hash, user_id, kind, created_by, created_at, expires_at) VALUES ('i', 'INVITE-HASH-777', 'u', 'new', 'owner', 'nu', 'nu')"
            )
            password_hash = conn.execute("SELECT password_hash FROM password_credentials").fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES ('AUTH_MODE', 'passkey', 'nu')")
        oauth_present = (await self.admin.get("/api/backup")).status_code == 200
        self.assertTrue(oauth_present)
        for links in (True, False):
            _, data = await self.make(links=links, passphrase=PASSPHRASE)
            text = self.unpacked(data).decode("utf-8")
            for needle in (
                password_hash,
                "CRED-ID-777",
                "PUBLIC-KEY-777",
                "RECOVERY-HASH-777",
                "TOTP-SECRET-777",
                "INVITE-HASH-777",
                "passkey_credentials",
                "password_credentials",
                "mfa_totp",
                "mfa_recovery_codes",
                "invites",
                "oauth_",
                "login_attempts",
                "AUTH_MODE",
                "SESSION_EPOCH",
                "ONBOARDING",
                "PUBLIC_BASE_URL",
                (self.data / "secret.key").read_text(),
            ):
                self.assertNotIn(needle, text, needle)

    async def test_the_links_are_encrypted_and_the_password_is_not_in_the_file(self) -> None:
        for key, value in SECRETS.items():
            await auth.set_secret(key, value)
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        text = self.unpacked(data).decode("utf-8")
        document = json.loads(text)
        sealed = document["secrets"]["sealed"]
        # Salt en token zijn willekeurige base64: een korte waarde als "nl" (CRISP_COUNTRY) staat daar vaak toevallig in.
        # Elke waarde mag dus nergens buiten die twee staan, een lange waarde nergens in het bestand, en wat in het blok
        # zit is echt versleuteld: alleen met het wachtwoord geeft het precies de koppelingen terug.
        outside = text.replace(sealed["token"], "").replace(sealed["salt"], "")
        for value in SECRETS.values():
            self.assertNotIn(value, outside)
            if len(value) >= 8:
                self.assertNotIn(value, text)
        # Scrypt (15 ms) hoort in een thread, ook in de test: de bewaker van de loop telt hem anders mee.
        self.assertEqual(await asyncio.to_thread(backup.unseal, sealed, PASSPHRASE), SECRETS)
        self.assertNotIn(PASSPHRASE, text)
        self.assertEqual(sorted(document["secrets"]["links"]), ["ah", "ai_anthropic", "ai_openai", "crisp", "jumbo", "mealie", "picnic"])
        self.assertEqual(sealed["kdf"], "scrypt")

    async def test_a_backup_without_links_has_none(self) -> None:
        for key, value in SECRETS.items():
            await auth.set_secret(key, value)
        _, data = await self.make(links=False)
        document = self.document(data)
        self.assertEqual(document["secrets"], {"links": [], "sealed": None})
        self.assertFalse(document["includes_links"])
        for value in SECRETS.values():
            self.assertNotIn(value, self.unpacked(data).decode("utf-8"))

    async def test_the_header_names_the_format_and_versions(self) -> None:
        _, data = await self.make()
        document = self.document(data)
        self.assertEqual((document["format"], document["format_version"]), ("mealieshopper-backup", 1))
        self.assertRegex(document["app_version"], r"^\d+\.\d+\.\d+")
        self.assertTrue(document["created_at"])
        self.assertEqual(list(document["tables"]), list(backup.DATA_TABLES))

    async def test_links_need_a_password_of_some_length(self) -> None:
        for passphrase in ("", "kort"):
            response = await self.admin.post("/api/backup", json={"links": True, "passphrase": passphrase})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json()["code"], "passphrase_short")
        self.assertEqual(list(self.data.glob(".backup-*")), [])  # ook een geweigerde aanvraag laat niets achter

    async def test_the_temporary_file_is_removed_after_the_download(self) -> None:
        await self.make(links=False)
        self.assertEqual(list(self.data.glob(".backup-*")), [])

    async def test_a_link_that_cannot_be_read_is_left_out(self) -> None:
        await auth.set_secret(mealie.SECRET_TOKEN, "MEALIE-TOKEN-12345678")
        with closing(self.connect()) as conn, conn:
            conn.execute("UPDATE app_settings SET value = 'gAAAAB-een-andere-sleutel' WHERE key = ?", (mealie.SECRET_TOKEN,))
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        self.assertEqual(self.document(data)["secrets"]["links"], [])


class OlderBackupTest(BackupCase):
    async def test_a_backup_from_before_prefer_organic_still_restores(self) -> None:
        # #218 gaf user_profiles de kolom prefer_organic; een back-up van daarvoor heeft hem niet en zet de schakelaar uit.
        self.seed()
        with closing(self.connect()) as conn, conn:
            conn.execute("UPDATE user_profiles SET prefer_organic = 1")
        _, data = await self.make()

        def older(doc):
            for row in doc["tables"]["user_profiles"]:
                del row["prefer_organic"]

        job = await self.restore(self.tweak(data, older))
        self.assertEqual(job["status"], "done", job)
        self.assertFalse((await profile.get("owner"))["preferOrganic"])

    async def test_a_backup_from_before_the_appearance_settings_still_restores(self) -> None:
        # De weergave gaf user_profiles de kolommen theme, dark_background en accent; een oudere back-up zet de standaard terug.
        self.seed()
        await profile.set_appearance(
            "owner",
            theme="dark",
            dark_background="grey",
            accent="#0a84ff",
            navbar_style="android",
            navbar_glass=0,
            cooking_mode=False,
            preferred_store="crisp",
        )
        _, data = await self.make()
        row = self.document(data)["tables"]["user_profiles"][0]
        self.assertEqual(
            (row["accent"], row["navbar_style"], row["navbar_glass"], row["cooking_mode"], row["preferred_store"]),
            ("#0a84ff", "android", 0, 0, "crisp"),
            "de weergave en de voorkeurssupermarkt zitten in de back-up",
        )

        def older(doc):
            for row in doc["tables"]["user_profiles"]:
                for column in ("theme", "dark_background", "accent", "navbar_style", "navbar_glass", "cooking_mode", "preferred_store"):
                    del row[column]

        job = await self.restore(self.tweak(data, older))
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(
            {
                key: (await profile.get("owner"))[key]
                for key in ("theme", "darkBackground", "accent", "navbarStyle", "navbarGlass", "cookingMode", "preferredStore")
            },
            {
                "theme": None,
                "darkBackground": "green",
                "accent": "",
                "navbarStyle": "auto",
                "navbarGlass": 60,
                "cookingMode": True,
                "preferredStore": "ah",
            },
        )

    async def test_a_backup_from_before_the_link_origin_still_restores_as_manual(self) -> None:
        # product_links kreeg de kolom origin (herkomst van de koppeling); een oudere back-up heeft hem niet en geeft `manual`.
        self.seed()
        _, data = await self.make()

        def older(doc):
            for row in doc["tables"]["product_links"]:
                del row["origin"]

        job = await self.restore(self.tweak(data, older))
        self.assertEqual(job["status"], "done", job)
        with closing(self.connect()) as conn:
            origins = [row["origin"] for row in conn.execute("SELECT origin FROM product_links")]
        self.assertEqual(origins, ["manual", "manual"])

    async def test_restore_of_a_3_x_backup_file_succeeds(self) -> None:
        # tests/fixtures/backup-3.13.1.json is gemaakt met de code van release 3.13.1 (commit 135bd86) op een lege
        # installatie: een AH-lijstje met twee artikelen, twee aanbiedingen van AH met hun geschiedenis en de eerste dag
        # van de week. Hoe je het opnieuw maakt staat in tests/fixtures/make_backup_3131.py.
        self.seed()
        data = FIXTURE_3131.read_bytes()
        self.assertEqual(json.loads(data)["app_version"], "3.13.1")
        job = await self.restore(data)
        self.assertEqual(job["status"], "done", job)
        self.assertEqual((job["summary"]["counts"]["lists"], job["summary"]["counts"]["offers"]), (1, 2))
        after = self.snapshot()
        self.assertEqual([row[:2] for row in after["ah_lists"]], [("LIJST-1", "Ontbijt")])
        self.assertEqual(len(after["ah_list_items"]), 2)
        with closing(self.connect()) as conn:
            titles = [row["title"] for row in conn.execute("SELECT title FROM offers ORDER BY position")]
            history = conn.execute("SELECT COUNT(*) FROM offer_history WHERE store = 'ah'").fetchone()[0]
            meta = [row["store"] for row in conn.execute("SELECT store FROM offers_meta")]
        self.assertEqual(titles, ["Spam in blik", "Scharreleieren"])
        self.assertEqual((history, meta), (2, ["ah"]))
        for table in ("jumbo_lists", "ah_orders", "user_profiles"):
            self.assertEqual(after[table], [], f"{table} is vervangen door de lege sectie uit het bestand")
        self.assertEqual(await auth.get_setting(mealie.SETTING_WEEK_START), "1")


class RefusalTest(BackupCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.seed()
        self.before = self.snapshot()
        _, self.data_bytes = await self.make()

    async def refused(self, data: bytes, code: str, status: int = 400) -> dict[str, Any]:
        response = await self.stage(data)
        self.assertEqual(response.status_code, status, response.get_json())
        self.assertEqual(response.get_json()["code"], code)
        self.assertEqual(self.staged_files(), [], "een geweigerd bestand blijft niet staan")
        self.assertEqual(self.snapshot(), self.before)
        return response.get_json()

    async def test_files_that_are_not_a_backup(self) -> None:
        for data in (
            b"",
            b"gewoon tekst",
            b"{kapot",
            b"[1, 2]",
            b'{"format": "iets-anders"}',
            b"PK\x03\x04" + b"0" * 100,
            b'{"format": "mealieshopper-backup", "format_version": NaN}',
        ):
            await self.refused(data, "not_a_backup")

    async def test_a_damaged_or_incomplete_gzip_file_is_refused(self) -> None:
        good = self.data_bytes
        for label, damaged in (
            ("het bestand houdt te vroeg op", good[: len(good) // 2]),
            ("de controlesom aan het eind klopt niet", good[:-8] + b"\x00" * 8),
            ("rommel achter het bestand", good + b"rommel achter het bestand"),
            ("begint als gzip maar is het niet", b"\x1f\x8b" + b"geen gzip"),
            ("beschadigde gegevens", good[:20] + bytes(b ^ 0xFF for b in good[20:60]) + good[60:]),
        ):
            with self.subTest(label):
                await self.refused(damaged, "bad_gzip")

    async def test_a_gzip_file_that_is_not_a_backup_is_refused(self) -> None:
        for content in (
            b"gewoon tekst",
            b"[1, 2]",
            b'{"format": "iets-anders"}',
            b"PK\x03\x04" + b"0" * 100,
            b'{"format": "mealieshopper-backup", "format_version": NaN}',
            gzip.compress(b'{"format": "mealieshopper-backup", "format_version": 1}'),  # gzip in gzip: niet uitgepakt, geen JSON
            b"",
        ):
            with self.subTest(content[:30]):
                await self.refused(gzip.compress(content), "not_a_backup")

    async def test_a_gzip_file_that_inflates_past_the_limit_is_refused(self) -> None:
        # De grootte staat in het bestand zelf: een klein bestand dat zich opblaast mag het geheugen niet vullen.
        bomb = gzip.compress(b"{" + b" " * (3 * 1024 * 1024))
        self.assertLess(len(bomb), 10_000)
        with mock.patch.object(backup, "MAX_UNPACKED_BYTES", 2 * 1024 * 1024):
            body = await self.refused(bomb, "too_large_unpacked", 413)
            self.assertIn("2 MB", body["error"])
            # Een echte back-up die er net onder blijft, kan wel.
            self.assertEqual((await self.stage(self.data_bytes)).status_code, 200)

    async def test_the_unpacked_limit_is_bounded_while_reading(self) -> None:
        # Een gzip-bestand van een paar KB dat naar gigabytes uitpakt: er worden nooit meer dan de grens + 1 byte gelezen.
        reads: list[int] = []
        original = gzip.GzipFile.read

        def spy(file: gzip.GzipFile, size: int = -1) -> bytes:
            reads.append(size)
            return original(file, size)

        with mock.patch.object(backup, "MAX_UNPACKED_BYTES", 1000), mock.patch.object(gzip.GzipFile, "read", spy):
            path = self.data / "bom.json.gz"
            path.write_bytes(gzip.compress(b"{" + b" " * 100_000))
            with self.assertRaises(backup.BackupError) as caught:
                backup.read_file(path)
        self.assertEqual(caught.exception.key, "too_large_unpacked")
        self.assertEqual(reads, [1001])

    async def test_a_newer_version_names_the_version_that_wrote_it(self) -> None:
        newer = self.tweak(self.data_bytes, lambda doc: doc.update(format_version=2, app_version="9.9.9"))
        body = await self.refused(newer, "newer_version")
        self.assertIn("9.9.9", body["error"])
        self.assertIn("bij", body["error"])  # "Werk MealieShopper eerst bij"

    async def test_parts_that_do_not_belong_are_refused(self) -> None:
        for table in ("passkey_credentials", "users", "oauth_tokens", "audit_log", "sqlite_master", "niet_bestaand"):
            data = self.tweak(self.data_bytes, lambda doc, t=table: doc["tables"].update({t: [{"id": "x"}]}))
            self.assertEqual((await self.refused(data, "bad_table"))["error"].count(table), 1)

    async def test_a_file_cannot_switch_off_the_login_or_plant_a_setting(self) -> None:
        for key in ("AUTH_MODE", "SESSION_EPOCH", "ONBOARDING_DONE", "PUBLIC_BASE_URL", "iets"):
            data = self.tweak(self.data_bytes, lambda doc, k=key: doc["settings"].update({k: "none"}))
            await self.refused(data, "bad_setting")
        self.assertTrue(await auth.auth_required())

    async def test_a_row_that_does_not_fit_names_the_table_and_the_line(self) -> None:
        def spoil(doc):
            doc["tables"]["jumbo_orders"][1]["state"] = {"niet": "toegestaan"}

        body = await self.refused(self.tweak(self.data_bytes, spoil), "bad_row")
        self.assertIn("jumbo_orders", body["error"])

    async def test_duplicates_and_missing_required_values_are_found(self) -> None:
        def duplicate(doc):
            doc["tables"]["ah_orders"].append(dict(doc["tables"]["ah_orders"][0]))

        def missing(doc):
            del doc["tables"]["offers"][0]["title"]

        body = await self.refused(self.tweak(self.data_bytes, duplicate), "bad_row")
        self.assertRegex(body["error"], r"ah_orders, regel 3")
        body = await self.refused(self.tweak(self.data_bytes, missing), "bad_row")
        self.assertRegex(body["error"], r"offers, regel 1")

    async def test_an_unknown_column_is_refused(self) -> None:
        def extra(doc):
            doc["tables"]["ah_lists"][0]["geheim"] = "x"

        self.assertIn("geheim", (await self.refused(self.tweak(self.data_bytes, extra), "bad_row"))["error"])

    async def test_an_avatar_is_read_again_and_not_taken_on_the_files_word(self) -> None:
        def spoil(doc):
            doc["tables"]["user_profiles"][0]["avatar"] = {"base64": "PHN2Zz48L3N2Zz4="}  # <svg></svg>, maar het bestand zegt image/png

        self.assertIn("user_profiles", (await self.refused(self.tweak(self.data_bytes, spoil), "bad_row"))["error"])

        def broken(doc):
            doc["tables"]["user_profiles"][0]["avatar"] = {"base64": "***"}

        await self.refused(self.tweak(self.data_bytes, broken), "bad_row")

    async def test_a_product_image_is_read_again_and_not_taken_on_the_files_word(self) -> None:
        def spoil(doc):
            doc["tables"]["product_images"][0]["data"] = {"base64": "PHN2Zz48L3N2Zz4="}  # <svg></svg>

        self.assertIn("product_images", (await self.refused(self.tweak(self.data_bytes, spoil), "bad_row"))["error"])

        def too_wide(doc):
            out = io.BytesIO()
            Image.new("RGB", (1500, 10)).save(out, "PNG")
            doc["tables"]["product_images"][0]["data"] = {"base64": base64.b64encode(out.getvalue()).decode("ascii")}

        self.assertIn("1024", (await self.refused(self.tweak(self.data_bytes, too_wide), "bad_row"))["error"])

    async def test_what_follows_from_a_product_image_is_worked_out_again(self) -> None:
        def lie(doc):
            row = doc["tables"]["product_images"][0]
            row.update(content_type="image/webp", width=999, height=999, digest="niet-waar")

        self.assertEqual((await self.restore(self.tweak(self.data_bytes, lie)))["status"], "done")
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT * FROM product_images ORDER BY id LIMIT 1").fetchone()
        expected = product_image(1)
        self.assertEqual(
            (row["content_type"], row["width"], row["height"], row["digest"]),
            (expected["content_type"], expected["width"], expected["height"], expected["digest"]),
        )

    async def test_a_file_over_the_limit_is_refused_and_not_kept(self) -> None:
        with mock.patch.object(backup, "MAX_STAGE_BYTES", 1000):
            await self.refused(self.data_bytes, "too_large", 413)

    async def test_one_bad_line_stops_the_whole_restore(self) -> None:
        def spoil(doc):
            doc["tables"]["picnic_orders"][0]["order_id"] = None

        data = self.tweak(self.data_bytes, spoil)
        self.junk()
        junk_state = self.snapshot()
        response = await self.stage(data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.snapshot(), junk_state)

    async def test_a_tampered_encrypted_block_is_refused(self) -> None:
        await auth.set_secret(mealie.SECRET_TOKEN, "MEALIE-TOKEN-12345678")
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        await auth.delete_secret(mealie.SECRET_TOKEN)
        # De inhoud wordt pas met het wachtwoord gelezen, dus deze bestanden komen wel klaar te staan en falen bij het starten.
        for change in (
            lambda doc: doc["secrets"]["sealed"].update(token="x" + doc["secrets"]["sealed"]["token"][1:]),
            lambda doc: doc["secrets"]["sealed"].update(n=2**30),  # de kosten staan in het bestand: een te hoge waarde mag de server niet vastzetten
            lambda doc: doc["secrets"]["sealed"].update(kdf="md5"),
        ):
            staged = await self.stage(self.tweak(data, change))
            self.assertEqual(staged.status_code, 200)
            started = await self.start(staged.get_json()["token"], PASSPHRASE)
            self.assertIn(started.status_code, (400, 403))
            await self.admin.delete(f"/api/backup/stage/{staged.get_json()['token']}")
        # Koppelingen aangekondigd zonder versleuteld blok: dat is een beschadigd bestand.
        self.assertEqual((await self.stage(self.tweak(data, lambda doc: doc["secrets"].update(sealed=None)))).status_code, 400)
        self.assertEqual(await auth.get_secret(mealie.SECRET_TOKEN), "")
        self.assertEqual(self.staged_files(), [])

    async def test_secrets_in_the_block_must_be_known_links(self) -> None:
        sealed = await asyncio.to_thread(backup.seal, {"AUTH_MODE": "none"}, PASSPHRASE)
        await auth.set_secret(mealie.SECRET_TOKEN, "MEALIE-TOKEN-12345678")
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        planted = self.tweak(data, lambda doc: doc["secrets"].update(sealed=sealed))
        staged = await self.stage(planted)
        self.assertEqual(staged.status_code, 200)
        started = await self.start(staged.get_json()["token"], PASSPHRASE)
        self.assertEqual(started.status_code, 400)
        self.assertEqual(started.get_json()["code"], "bad_setting")


class StageTest(BackupCase):
    async def test_the_stage_answers_with_a_summary_and_changes_nothing(self) -> None:
        self.seed()
        before, settings = self.snapshot(), self.settings()
        _, data = await self.make(links=False)
        self.wipe()
        wiped = self.snapshot()
        response = await self.stage(data)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertRegex(body["token"], r"^[0-9a-f]{32}$")
        self.assertEqual(body["counts"]["lists"], 4)  # twee rijen in elke van de twee tabellen met lijstjes (AH en Jumbo)
        self.assertEqual(body["counts"]["offerHistory"], 2)
        self.assertEqual(body["counts"]["prices"], 2)
        self.assertEqual(body["links"], [])
        self.assertFalse(body["needsPassphrase"])
        self.assertTrue(body["createdAt"] and body["appVersion"])
        self.assertEqual(self.snapshot(), wiped)
        self.assertNotEqual(before, wiped)
        self.assertEqual(self.settings(), settings)
        self.assertEqual(len(self.staged_files()), 1)

    async def test_changing_your_mind_removes_the_file(self) -> None:
        token = (await self.stage((await self.make())[1])).get_json()["token"]
        self.assertEqual((await self.admin.delete(f"/api/backup/stage/{token}")).status_code, 200)
        self.assertEqual(self.staged_files(), [])
        self.assertEqual((await self.start(token)).status_code, 404)

    async def test_a_token_must_look_like_a_token(self) -> None:
        for token in ("../x", "..%2Fsecret", "x" * 32, "A" * 32, "0" * 31, ""):
            self.assertEqual((await self.start(token)).status_code, 404, token)
        self.assertEqual((await self.admin.delete("/api/backup/stage/..")).status_code, 404)

    async def test_a_token_works_once(self) -> None:
        token = (await self.stage((await self.make())[1])).get_json()["token"]
        self.assertEqual((await self.start(token)).status_code, 202)
        await self.wait()
        self.assertEqual((await self.start(token)).status_code, 404)
        self.assertEqual(self.staged_files(), [])

    async def test_staged_files_that_were_never_used_are_cleared_the_next_time(self) -> None:
        old = self.data / (".restore-" + "a" * 32)
        old.write_bytes(b"oud")
        os.utime(old, (time.time() - 2 * 3600, time.time() - 2 * 3600))
        young = self.data / (".restore-" + "b" * 32)
        young.write_bytes(b"jong")
        self.assertEqual((await self.stage((await self.make())[1])).status_code, 200)
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())

    async def test_a_factory_reset_takes_a_staged_file_along(self) -> None:
        await self.stage((await self.make())[1])
        removed = await factory_reset.wipe_data()
        self.assertEqual(self.staged_files(), [])
        self.assertTrue(any(name.startswith(".restore-") for name in removed))

    async def test_the_staged_file_is_not_readable_by_others(self) -> None:
        await self.stage((await self.make())[1])
        path = next(self.data.glob(".restore-*"))
        self.assertEqual(path.stat().st_mode & 0o077, 0)


class ChunkedUploadTest(BackupCase):
    """Het scherm stuurt een back-up in stukken (uploads.py): één verzoek van 100 MB komt niet door elke proxy."""

    def parts(self):
        return sorted(path.name for path in self.data.glob(".restore-*.part"))

    async def put(self, token, offset, data: bytes):
        return await self.admin.put(f"/api/backup/uploads/{token}?offset={offset}", data=data, content_type="application/octet-stream")

    async def begin(self, size):
        return await self.admin.post("/api/backup/uploads", json={"size": size})

    async def test_a_backup_in_pieces_gives_the_same_summary_and_restores(self):
        self.seed()
        before, settings = self.snapshot(), self.settings()
        _, data = await self.make(links=False)
        self.assertGreater(len(data), 3000)  # dus echt meerdere stukken
        whole = (await self.stage(data)).get_json()
        self.wipe()
        token, staged = await self.upload(data)
        self.assertEqual(staged.status_code, 200, staged.get_json())
        body = staged.get_json()
        self.assertEqual(body["token"], token)
        self.assertEqual({k: v for k, v in body.items() if k != "token"}, {k: v for k, v in whole.items() if k != "token"})
        self.assertEqual(self.parts(), [])
        self.assertIn(".restore-" + token, self.staged_files())
        self.assertEqual((await self.start(token)).status_code, 202)
        self.assertEqual((await self.wait())["status"], "done")
        expected = dict(before)
        for table in backup.USER_TABLES:  # "ghost" bestaat hier niet: zijn profiel, keuzes en voorraadkast gaan niet terug
            expected[table] = [row for row in before[table] if row[0] == "owner"]
        self.assertEqual(self.snapshot(), expected)
        self.assertEqual(self.settings(), settings)

    async def test_a_part_that_does_not_follow_on_gets_what_the_server_has(self):
        _, data = await self.make()
        token = (await self.begin(len(data))).get_json()["token"]
        self.assertEqual((await self.put(token, 0, data[:100])).get_json(), {"received": 100})
        for offset in (0, 50, 200, "x", ""):  # het antwoord ging verloren en het stuk komt nog eens, of het sluit niet aan
            response = await self.admin.put(
                f"/api/backup/uploads/{token}?offset={offset}", data=data[100:200], content_type="application/octet-stream"
            )
            self.assertEqual(response.status_code, 409, offset)
            self.assertEqual(response.get_json()["received"], 100)
            self.assertEqual(response.get_json()["code"], "upload_out_of_order")
        self.assertEqual((self.data / f".restore-{token}.part").read_bytes(), data[:100])  # niets dubbel geplakt
        self.assertEqual((await self.put(token, 100, data[100:])).get_json(), {"received": len(data)})
        self.assertEqual((await self.admin.post(f"/api/backup/uploads/{token}/stage", json={"size": len(data)})).status_code, 200)

    async def test_a_file_that_is_too_large_is_refused_before_the_first_byte(self):
        response = await self.begin(backup.MAX_STAGE_BYTES + 1)
        self.assertEqual((response.status_code, response.get_json()["code"]), (413, "upload_too_large"))
        self.assertIn("200 MB", response.get_json()["error"])
        for size in (0, -1, "10", None, True, 1.5):
            self.assertEqual((await self.begin(size)).status_code, 400, size)
        self.assertEqual(self.parts(), [])

    async def test_a_part_larger_than_agreed_is_refused_and_leaves_nothing_behind(self):
        token = (await self.begin(5000)).get_json()["token"]
        await self.put(token, 0, b"{" * 10)
        with mock.patch.object(uploads, "CHUNK_BYTES", 100):
            response = await self.put(token, 10, b"x" * 101)
        self.assertEqual((response.status_code, response.get_json()["code"]), (413, "upload_chunk_too_large"))
        self.assertEqual((self.data / f".restore-{token}.part").read_bytes(), b"{" * 10)

    async def test_the_upload_never_grows_past_the_limit(self):
        token = (await uploads.begin(backup.STAGE_PREFIX, 10, 10))["token"]
        with self.assertRaises(uploads.UploadError) as caught:
            await uploads.append(backup.STAGE_PREFIX, token, 0, chunks(b"x" * 11, 4), None, 10)
        self.assertEqual((caught.exception.key, caught.exception.status), ("too_large", 413))
        self.assertEqual((self.data / f".restore-{token}.part").read_bytes(), b"")  # een half stuk blijft niet staan

    async def test_a_part_that_gets_stuck_does_not_hold_up_the_others(self):
        # Een stuk dat onderweg blijft steken (de proxy geeft de rest nooit door) mag de volgende poging niet laten
        # wachten: het lezen gebeurt zonder slot, alleen het schrijven loopt onder het slot.
        token = (await uploads.begin(backup.STAGE_PREFIX, 100, 100))["token"]
        release, reading = asyncio.Event(), asyncio.Event()

        async def stuck_body() -> AsyncIterator[bytes]:
            yield b"{" * 10
            reading.set()
            await release.wait()

        stuck = asyncio.create_task(uploads.append(backup.STAGE_PREFIX, token, 0, stuck_body(), 20, 100))
        await asyncio.wait_for(reading.wait(), 5)
        started = time.monotonic()
        self.assertEqual(await uploads.append(backup.STAGE_PREFIX, token, 0, chunks(b"{" * 20, 20), 20, 100), {"received": 20})
        self.assertLess(time.monotonic() - started, 1)
        release.set()
        with self.assertRaises(uploads.UploadError) as caught:
            await asyncio.wait_for(stuck, 5)
        self.assertEqual((caught.exception.key, caught.exception.params["received"]), ("out_of_order", 20))  # te laat: niets dubbel
        self.assertEqual((self.data / f".restore-{token}.part").read_bytes(), b"{" * 20)

    async def test_a_part_that_goes_silent_is_given_up_with_408(self):
        # 3.x zette een tijdslimiet op de socket van gunicorn. Nu geldt READ_TIMEOUT_SECONDS als grens op de stilte tussen
        # twee stukken van het lichaam (uploads.read_while_arriving).
        token = (await uploads.begin(backup.STAGE_PREFIX, 100, 100))["token"]

        async def silent() -> AsyncIterator[bytes]:
            yield b"{" * 5
            await asyncio.Event().wait()  # de verbinding blijft open, maar er komt niets meer

        started = time.monotonic()
        with (
            mock.patch.object(uploads, "READ_TIMEOUT_SECONDS", 0.2),
            self.assertLogs("mealieshopper.uploads", "WARNING") as logged,
            self.assertRaises(uploads.UploadError) as caught,
        ):
            await uploads.append(backup.STAGE_PREFIX, token, 0, silent(), 20, 100)
        self.assertGreaterEqual(time.monotonic() - started, 0.2)
        self.assertEqual((caught.exception.key, caught.exception.status), ("stalled", 408))
        self.assertIn("na 5 bytes", logged.output[0])
        self.assertEqual((self.data / f".restore-{token}.part").read_bytes(), b"")
        self.assertEqual(uploads.READ_TIMEOUT_SECONDS, 30)
        self.assertEqual(await uploads.append(backup.STAGE_PREFIX, token, 0, chunks(b"{", 1), 1, 100), {"received": 1})

    async def test_a_part_that_goes_silent_over_http_gets_408_with_its_code(self):
        token = (await self.begin(100)).get_json()["token"]
        with mock.patch.object(uploads, "READ_TIMEOUT_SECONDS", 0.2):
            async with self.admin.stream(
                f"/api/backup/uploads/{token}?offset=0", {"Content-Type": "application/octet-stream"}, method="PUT"
            ) as connection:
                await connection.send(b"{" * 5)  # en daarna niets meer
            response = await asyncio.wait_for(connection.as_response(), 5)
        self.assertEqual(response.status_code, 408)
        self.assertEqual((await response.get_json())["code"], "upload_stalled")
        self.assertEqual((self.data / f".restore-{token}.part").read_bytes(), b"")

    async def test_an_incomplete_upload_is_not_checked_and_is_removed(self):
        _, data = await self.make()
        token = (await self.begin(len(data))).get_json()["token"]
        await self.put(token, 0, data[:100])
        response = await self.admin.post(f"/api/backup/uploads/{token}/stage", json={"size": len(data)})
        self.assertEqual((response.status_code, response.get_json()["code"]), (409, "upload_incomplete"))
        self.assertEqual(self.staged_files(), [])
        self.assertEqual((await self.put(token, 100, data[100:])).status_code, 404)

    async def test_a_refused_file_in_pieces_leaves_nothing_behind(self):
        token, response = await self.upload(b'{"format": "iets anders", "tables": {}}', chunk=7)
        self.assertEqual((response.status_code, response.get_json()["code"]), (400, "not_a_backup"))
        self.assertEqual(self.staged_files(), [])
        self.assertEqual((await self.start(token)).status_code, 404)

    async def test_a_body_that_is_not_an_object_is_refused_without_a_server_error(self):
        # 3.22 gaf hier een 500 (AttributeError op body.get). Nu telt het als een lichaam zonder size, zoals `{}`.
        for body in ([1], "x", 5, None):
            begun = await self.admin.post("/api/backup/uploads", json=body)
            self.assertEqual((begun.status_code, begun.get_json()["code"]), (400, "upload_empty"), body)
        for body in ([1], "x", 5):
            token = (await self.begin(10)).get_json()["token"]
            await self.put(token, 0, b"{" * 10)
            response = await self.admin.post(f"/api/backup/uploads/{token}/stage", json=body)
            self.assertEqual((response.status_code, response.get_json()["code"]), (409, "upload_incomplete"), body)
        self.assertEqual(self.parts(), [])

    async def test_tokens_must_look_like_tokens(self):
        for token in ("..", "x" * 32, "0" * 31, "0" * 32):
            self.assertEqual((await self.put(token, 0, b"{")).status_code, 404, token)
            self.assertEqual((await self.admin.post(f"/api/backup/uploads/{token}/stage", json={"size": 1})).status_code, 404, token)
        self.assertEqual((await self.admin.delete("/api/backup/uploads/..")).status_code, 404)

    async def test_changing_your_mind_halfway_removes_the_part(self):
        token = (await self.begin(100)).get_json()["token"]
        await self.put(token, 0, b"{" * 10)
        self.assertEqual((await self.admin.delete(f"/api/backup/uploads/{token}")).status_code, 200)
        self.assertEqual(self.parts(), [])

    async def test_an_abandoned_upload_is_cleared_when_a_new_one_begins(self):
        old = self.data / (".restore-" + "a" * 32 + ".part")
        old.write_bytes(b"oud")
        os.utime(old, (time.time() - 2 * 3600, time.time() - 2 * 3600))
        young = self.data / (".restore-" + "b" * 32 + ".part")
        young.write_bytes(b"jong")
        self.assertEqual((await self.begin(10)).status_code, 200)
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())

    async def test_a_part_is_private_and_goes_with_a_factory_reset(self):
        token = (await self.begin(100)).get_json()["token"]
        await self.put(token, 0, b"{" * 10)
        path = self.data / f".restore-{token}.part"
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertIn(path.name, (await factory_reset.wipe_data()))
        self.assertFalse(path.exists())


class OptionalPartsTest(BackupCase):
    """De aanbiedingen van nu en de historie mogen bij het maken weg, en bij het terugzetten (net als de koppelingen) blijven."""

    OFFERS = ("offers", "offers_meta")
    HISTORY = ("offer_history",)

    def change_offers(self):
        """Wat er op deze installatie staat na het maken van de back-up: andere aanbiedingen en een andere historie."""
        with closing(self.connect()) as conn, conn:
            conn.execute("INSERT INTO offers (store, product_id, position, title) VALUES ('ah', 'nu', 1, 'Van nu')")
            conn.execute("INSERT INTO offers_meta (store, synced_at) VALUES ('nu', 'vandaag')")
            conn.execute("INSERT INTO offer_history (store, product_id, title, first_seen, last_seen) VALUES ('ah', 'nu', 'Van nu', 'a', 'b')")

    def tables(self, names):
        snapshot = self.snapshot()
        return {name: snapshot[name] for name in names}

    async def test_a_backup_without_the_offers_leaves_them_out_and_says_so(self):
        self.seed()
        response, data = await self.make(offers=False, offerHistory=False)
        self.assertEqual(response.status_code, 200)
        document = self.document(data)
        self.assertEqual(document["left_out"], ["offerHistory", "offers"])
        for table in self.OFFERS + self.HISTORY:
            self.assertNotIn(table, document["tables"])
        self.assertIn("price_observations", document["tables"])
        body = (await self.stage(data)).get_json()
        self.assertEqual(body["leftOut"], ["offerHistory", "offers"])
        self.assertEqual((body["counts"]["offers"], body["counts"]["offerHistory"], body["counts"]["prices"]), (0, 0, 2))
        _, everything = await self.make()
        self.assertEqual(self.document(everything)["left_out"], [])
        self.assertGreater(len(everything), len(data))

    async def test_what_a_backup_left_out_stays_as_it_is_and_the_rest_is_replaced(self):
        self.seed()
        before = self.snapshot()
        _, data = await self.make(offerHistory=False)
        self.change_offers()
        self.junk()
        history = self.tables(self.HISTORY)
        job = await self.restore(data)
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["summary"]["kept"], ["offerHistory"])
        self.assertEqual(self.tables(self.HISTORY), history)  # de historie van nu, niet die van de back-up
        self.assertEqual(self.tables(self.OFFERS), {table: before[table] for table in self.OFFERS})  # wel teruggezet
        self.assertEqual(self.snapshot()["ah_lists"], before["ah_lists"])  # de rommel is weg

    async def test_parts_you_untick_when_restoring_stay_as_they_are(self):
        self.seed()
        before = self.snapshot()
        _, data = await self.make()
        self.change_offers()
        offers = self.tables(self.OFFERS)
        token = (await self.stage(data)).get_json()["token"]
        started = await self.admin.post("/api/backup/jobs", json={"token": token, "offers": False})
        self.assertEqual(started.status_code, 202, started.get_json())
        job = await self.wait()
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["summary"]["kept"], ["offers"])
        self.assertEqual(job["summary"]["counts"]["offers"], 0)
        self.assertEqual(self.tables(self.OFFERS), offers)
        self.assertEqual(self.tables(self.HISTORY), {table: before[table] for table in self.HISTORY})

    async def test_without_the_links_no_password_is_needed_and_the_links_of_now_stay(self):
        # Wachtwoord kwijt: de gegevens terugzetten kan dan toch, zonder de koppelingen uit het bestand.
        self.seed()
        before = self.snapshot()
        await auth.set_secret(mealie.SECRET_TOKEN, "MEALIE-TOKEN-12345678")
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        await auth.set_secret(mealie.SECRET_TOKEN, "TOKEN-VAN-NU-87654321")
        self.wipe()
        token = (await self.stage(data)).get_json()["token"]
        self.assertEqual((await self.start(token)).get_json()["code"], "needs_passphrase")  # met de koppelingen: wel een wachtwoord
        started = await self.admin.post("/api/backup/jobs", json={"token": token, "links": False})
        self.assertEqual(started.status_code, 202, started.get_json())
        job = await self.wait()
        self.assertEqual(job["status"], "done", job)
        self.assertTrue(job["summary"]["linksKept"])
        self.assertEqual((await auth.get_secret(mealie.SECRET_TOKEN)), "TOKEN-VAN-NU-87654321")
        self.assertEqual(self.snapshot()["offer_history"], before["offer_history"])

    async def test_an_edited_file_that_hides_a_part_is_refused(self):
        self.seed()
        _, data = await self.make()
        for change in (
            lambda doc: doc.update(left_out=["offers"]),  # zegt dat het er niet in zit, maar het staat er wel
            lambda doc: doc.update(left_out=["users"]),
            lambda doc: doc.update(left_out="offers"),
        ):
            response = await self.stage(self.tweak(data, change))
            self.assertEqual((response.status_code, response.get_json()["code"]), (400, "bad_structure"))
        self.assertEqual(self.staged_files(), [])

    async def test_an_older_backup_without_left_out_replaces_the_offers_as_before(self):
        self.seed()
        before = self.snapshot()
        _, data = await self.make()
        older = self.tweak(data, lambda doc: doc.pop("left_out"))
        self.change_offers()
        self.assertEqual((await self.restore(older))["summary"]["kept"], [])
        self.assertEqual(self.tables(self.OFFERS + self.HISTORY), {table: before[table] for table in self.OFFERS + self.HISTORY})

    async def test_a_file_that_left_the_offers_out_keeps_the_tables_it_always_had(self):
        # Wat een eerdere versie in `left_out` zette (offers en offerHistory) hoort bij dezelfde tabellen als toen, en de stand van
        # de synchronisatie (offers_schedule) zit er ook zonder de aanbiedingen in: anders weigert prepare() zo'n bestand.
        self.assertEqual(backup.PARTS["offers"], ("offers", "offers_meta"))
        self.assertEqual(backup.PARTS["offerHistory"], ("offer_history",))
        self.seed()
        _, data = await self.make(offers=False, offerHistory=False)
        self.assertIn("offers_schedule", self.document(data)["tables"])


class CompressionTest(BackupCase):
    """De download is een gzip-bestand (.json.gz). Het terugzetten herkent gzip op de eerste bytes en blijft gewone JSON lezen."""

    def expected_after_restore(self, before: dict[str, list[tuple]]) -> dict[str, list[tuple]]:
        expected = dict(before)
        for table in backup.USER_TABLES:  # "ghost" bestaat hier niet: zijn profiel, keuzes en voorraadkast gaan niet terug
            expected[table] = [row for row in before[table] if row[0] == "owner"]
        return expected

    async def test_the_download_is_a_gzip_file_with_its_own_name_and_type(self):
        self.seed()
        response, data = await self.make()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data[:2], b"\x1f\x8b")
        self.assertEqual(response.headers["Content-Type"], "application/gzip")
        self.assertRegex(response.headers["Content-Disposition"], r'filename="mealieshopper-backup-\d{8}-\d{6}\.json\.gz"')
        self.assertNotIn("Content-Encoding", response.headers, "de browser mag het bestand niet zelf uitpakken")
        self.assertEqual(int(response.headers["Content-Length"]), len(data))
        raw = gzip.decompress(data)
        self.assertEqual(int(response.headers["X-Backup-Raw-Bytes"]), len(raw), "het scherm toont wat inpakken opleverde")
        self.assertLess(len(data), len(raw) // 2, "een back-up is JSON met veel herhaling: inpakken moet er veel van afhalen")
        self.assertEqual(json.loads(raw)["format"], "mealieshopper-backup")
        self.assertEqual(list(self.data.glob(".backup-*")), [], "ook het ingepakte bestand blijft niet staan")

    async def test_the_gzip_header_holds_no_name_of_a_temporary_file(self):
        _, data = await self.make()
        self.assertEqual(data[3] & 0x08, 0, "FNAME staat uit")
        self.assertNotIn(b".backup-", data[:64])

    async def test_a_compressed_and_a_plain_backup_both_restore(self):
        self.seed()
        before = self.snapshot()
        _, packed = await self.make()
        for form, label in ((packed, "gzip"), (self.unpacked(packed), "gewone JSON")):
            with self.subTest(form=label):
                self.wipe()
                self.junk()
                job = await self.restore(form)
                self.assertEqual(job["status"], "done", job)
                self.assertEqual(self.snapshot(), self.expected_after_restore(before))

    async def test_a_plain_file_gives_the_same_summary_as_a_compressed_one(self):
        self.seed()
        _, packed = await self.make()
        first = (await self.stage(packed)).get_json()
        second = (await self.stage(self.unpacked(packed))).get_json()
        for body in (first, second):
            body.pop("token")
        self.assertEqual(first, second)

    async def test_the_format_is_decided_by_the_first_bytes_and_not_by_the_name(self):
        _, packed = await self.make()
        for name, content in (("terug.json", packed), ("terug.json.gz", self.unpacked(packed)), ("terug", packed)):
            with self.subTest(name=name):
                path = self.data / name
                path.write_bytes(content)
                self.assertEqual(backup.read_file(path)["format"], "mealieshopper-backup")

    async def test_the_old_3_x_file_is_still_a_plain_file(self):
        self.assertNotEqual(FIXTURE_3131.read_bytes()[:2], b"\x1f\x8b", "de fixture blijft het bewijs dat gewone JSON werkt")

    async def test_a_backup_in_pieces_restores_compressed_too(self):
        self.seed()
        before = self.snapshot()
        _, packed = await self.make()
        self.wipe()
        token, staged = await self.upload(packed, chunk=700)
        self.assertEqual(staged.status_code, 200, staged.get_json())
        self.assertGreater(len(packed), 700, "meer dan een stuk")
        self.assertEqual((await self.start(token)).status_code, 202)
        self.assertEqual((await self.wait())["status"], "done")
        self.assertEqual(self.snapshot(), self.expected_after_restore(before))


class PartsTest(BackupCase):
    """Elk onderdeel van de back-up is los te kiezen: bij het maken, en bij het terugzetten."""

    def test_every_data_table_is_in_exactly_one_part(self):
        tables = [table for part_tables in backup.PARTS.values() for table in part_tables]
        self.assertEqual(sorted(tables), sorted(backup.DATA_TABLES), "een tabel mist in een onderdeel, of staat in twee")

    def test_the_counts_belong_to_the_parts(self):
        for group, tables in backup.COUNT_GROUPS.items():
            self.assertIn(group, backup.PARTS)
            self.assertLessEqual(set(tables), set(backup.PARTS[group]), group)

    def test_a_part_is_never_mistaken_for_another_field_of_the_request(self):
        self.assertTrue(set(backup.PARTS).isdisjoint({"links", "passphrase", "token"}))

    def test_every_part_has_a_name_on_the_screen_in_both_languages(self):
        for lang in ("nl", "en"):
            source = (ROOT / "static" / "i18n" / f"{lang}.js").read_text(encoding="utf-8")
            self.assertIn('"backup.part_count":', source)
            for part in backup.PARTS:
                self.assertIn(f'"backup.part.{part}":', source, (lang, part))

    async def test_the_screen_gets_the_parts_from_the_server_in_its_order(self):
        info = (await self.admin.get("/api/backup")).get_json()
        self.assertEqual(info["parts"], list(backup.PARTS))

    async def test_a_backup_holds_only_the_parts_that_are_chosen(self):
        self.seed()
        await auth.set_setting(mealie.SETTING_WEEK_START, "6")
        for part, tables in backup.PARTS.items():
            with self.subTest(part=part):
                response, data = await self.make(**{other: False for other in backup.PARTS if other != part})
                self.assertEqual(response.status_code, 200)
                document = self.document(data)
                self.assertEqual(document["left_out"], sorted(set(backup.PARTS) - {part}))
                self.assertEqual(set(document["tables"]), set(tables))
                self.assertEqual(bool(document["settings"]), part == backup.SETTINGS_PART, "de instellingen horen bij hun eigen onderdeel")

    async def test_a_smaller_choice_gives_a_smaller_file(self):
        self.seed()
        _, everything = await self.make()
        _, one = await self.make(**{other: False for other in backup.PARTS if other != "lists"})
        self.assertLess(len(one), len(everything))

    async def test_each_part_restores_alone_and_leaves_the_rest_as_it_is(self):
        self.seed()
        await auth.set_setting(mealie.SETTING_WEEK_START, "6")
        before = self.snapshot()
        _, data = await self.make()
        for part, tables in backup.PARTS.items():
            with self.subTest(part=part):
                self.wipe()
                await auth.set_setting(mealie.SETTING_WEEK_START, "2")
                token = (await self.stage(data)).get_json()["token"]
                body = {"token": token, "links": False, **{other: False for other in backup.PARTS if other != part}}
                started = await self.admin.post("/api/backup/jobs", json=body)
                self.assertEqual(started.status_code, 202, started.get_json())
                job = await self.wait()
                self.assertEqual(job["status"], "done", job)
                after = self.snapshot()
                for table in backup.DATA_TABLES:
                    if table in tables:
                        expected = [row for row in before[table] if table not in backup.USER_TABLES or row[0] == "owner"]
                    else:
                        expected = []  # gebleven zoals het was: leeg
                    self.assertEqual(after[table], expected, table)
                week_start = "6" if part == backup.SETTINGS_PART else "2"
                self.assertEqual(await auth.get_setting(mealie.SETTING_WEEK_START), week_start)
                self.assertEqual(job["summary"]["kept"], sorted(set(backup.PARTS) - {part}))

    async def test_what_a_backup_left_out_stays_as_it_is_for_any_part(self):
        self.seed()
        before = self.snapshot()
        keep = ("lists", "prices")
        _, data = await self.make(**{part: False for part in backup.PARTS if part not in keep})
        self.wipe()
        self.junk()  # een lijstje (onderdeel lists) en een aanbiedingenstand (onderdeel offers)
        job = await self.restore(data)
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["summary"]["kept"], sorted(set(backup.PARTS) - set(keep)))
        after = self.snapshot()
        self.assertEqual(after["ah_lists"], before["ah_lists"], "het onderdeel in het bestand wordt vervangen")
        self.assertEqual(after["price_observations"], before["price_observations"])
        self.assertEqual(after["offers"], [], "wat het bestand niet heeft, blijft zoals het was")
        with closing(self.connect()) as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM offers_meta WHERE store = 'junk'").fetchone())

    async def test_the_summary_counts_every_part_that_can_be_counted(self):
        self.seed()
        _, data = await self.make()
        body = (await self.stage(data)).get_json()
        self.assertEqual(set(body["counts"]), set(backup.COUNT_GROUPS))
        self.assertEqual(body["leftOut"], [])

    async def test_the_settings_can_be_left_out_and_then_stay_as_they_are(self):
        await auth.set_setting("AI_PROVIDER", "anthropic")
        await auth.set_setting(mealie.SETTING_WEEK_START, "6")
        self.seed()
        _, data = await self.make(settings=False)
        document = self.document(data)
        self.assertEqual((document["settings"], document["left_out"]), ({}, ["settings"]))
        self.assertNotIn("offers_schedule", document["tables"])
        await auth.set_setting("AI_PROVIDER", "openai")
        await auth.set_setting(mealie.SETTING_WEEK_START, "2")
        job = await self.restore(data)
        self.assertEqual((job["status"], job["summary"]["kept"]), ("done", ["settings"]))
        self.assertEqual(await auth.get_setting("AI_PROVIDER"), "openai")
        self.assertEqual(await auth.get_setting(mealie.SETTING_WEEK_START), "2")

    async def test_the_settings_you_untick_when_restoring_stay_as_they_are(self):
        await auth.set_setting(mealie.SETTING_WEEK_START, "6")
        _, data = await self.make()
        await auth.set_setting(mealie.SETTING_WEEK_START, "2")
        token = (await self.stage(data)).get_json()["token"]
        started = await self.admin.post("/api/backup/jobs", json={"token": token, "settings": False})
        self.assertEqual(started.status_code, 202, started.get_json())
        self.assertEqual((await self.wait())["summary"]["kept"], ["settings"])
        self.assertEqual(await auth.get_setting(mealie.SETTING_WEEK_START), "2")

    async def test_an_edited_file_that_hides_the_settings_is_refused(self):
        await auth.set_setting(mealie.SETTING_WEEK_START, "6")
        _, data = await self.make()
        self.assertTrue(self.document(data)["settings"])
        response = await self.stage(self.tweak(data, lambda doc: doc.update(left_out=["settings"])))  # zegt weg, maar ze staan erin
        self.assertEqual((response.status_code, response.get_json()["code"]), (400, "bad_structure"))
        self.assertEqual(self.staged_files(), [])

    async def test_nothing_chosen_is_refused_and_leaves_nothing_behind(self):
        response = await self.admin.post("/api/backup", json={"links": False, **{part: False for part in backup.PARTS}})
        self.assertEqual((response.status_code, response.get_json()["code"]), (400, "nothing_selected"))
        self.assertEqual(list(self.data.glob(".backup-*")), [])

    async def test_the_links_alone_are_a_backup(self):
        await auth.set_secret(mealie.SECRET_TOKEN, "MEALIE-TOKEN-12345678")
        response, data = await self.make(links=True, passphrase=PASSPHRASE, **{part: False for part in backup.PARTS})
        self.assertEqual(response.status_code, 200)
        document = self.document(data)
        self.assertEqual((document["tables"], document["secrets"]["links"]), ({}, ["mealie"]))
        await auth.set_secret(mealie.SECRET_TOKEN, "ANDER-87654321")
        self.assertEqual((await self.restore(data, PASSPHRASE))["status"], "done")
        self.assertEqual(await auth.get_secret(mealie.SECRET_TOKEN), "MEALIE-TOKEN-12345678")

    async def test_restoring_only_the_links_leaves_every_part_alone(self):
        self.seed()
        await auth.set_secret(mealie.SECRET_TOKEN, "MEALIE-TOKEN-12345678")
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        await auth.set_secret(mealie.SECRET_TOKEN, "ANDER-87654321")
        self.junk()
        before = self.snapshot()
        token = (await self.stage(data)).get_json()["token"]
        body = {"token": token, "passphrase": PASSPHRASE, **{part: False for part in backup.PARTS}}
        started = await self.admin.post("/api/backup/jobs", json=body)
        self.assertEqual(started.status_code, 202, started.get_json())
        job = await self.wait()
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(await auth.get_secret(mealie.SECRET_TOKEN), "MEALIE-TOKEN-12345678")

    async def test_restoring_nothing_is_refused_and_keeps_the_file_for_a_new_choice(self):
        self.seed()
        _, data = await self.make()
        before = self.snapshot()
        token = (await self.stage(data)).get_json()["token"]
        body = {"token": token, "links": False, **{part: False for part in backup.PARTS}}
        response = await self.admin.post("/api/backup/jobs", json=body)
        self.assertEqual((response.status_code, response.get_json()["code"]), (400, "nothing_to_restore"))
        self.assertEqual(len(self.staged_files()), 1, "het bestand blijft staan: de beheerder kiest opnieuw")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((await self.start(token)).status_code, 202)  # hetzelfde token werkt nog
        self.assertEqual((await self.wait())["status"], "done")

    def test_a_plan_with_everything_skipped_has_nothing_to_restore(self):
        plan = backup.prepare({"format": backup.FORMAT, "tables": {}})
        self.assertTrue(plan.restores_anything())
        plan.skip(parts=list(backup.PARTS))
        self.assertFalse(plan.restores_anything())
        with_links = backup.prepare({"format": backup.FORMAT, "secrets": {"links": ["mealie"], "sealed": {}}, "tables": {}})
        with_links.skip(parts=list(backup.PARTS))
        self.assertTrue(with_links.restores_anything(), "de koppelingen zijn ook iets om terug te zetten")
        with_links.skip(links=True)
        self.assertFalse(with_links.restores_anything())


class PassphraseTest(BackupCase):
    async def prepare(self) -> bytes:
        await auth.set_secret(mealie.SECRET_TOKEN, "MEALIE-TOKEN-12345678")
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        await auth.delete_secret(mealie.SECRET_TOKEN)
        return data

    async def test_the_summary_says_a_password_is_needed(self) -> None:
        body = (await self.stage(await self.prepare())).get_json()
        self.assertTrue(body["needsPassphrase"])
        self.assertEqual(body["links"], ["mealie"])

    async def test_a_missing_or_wrong_password_changes_nothing_and_keeps_the_file(self) -> None:
        token = (await self.stage(await self.prepare())).get_json()["token"]
        for passphrase, code, status in (("", "needs_passphrase", 400), ("verkeerd wachtwoord", "wrong_passphrase", 403)):
            response = await self.start(token, passphrase)
            self.assertEqual((response.status_code, response.get_json()["code"]), (status, code))
            self.assertEqual(self.staged_files(), [".restore-" + token])
        self.assertEqual(await auth.get_secret(mealie.SECRET_TOKEN), "")
        self.assertEqual((await self.admin.get("/api/backup/jobs/latest")).get_json()["job"], None)
        self.assertEqual((await self.start(token, PASSPHRASE)).status_code, 202)  # en meteen opnieuw proberen kan
        self.assertEqual((await self.wait())["status"], "done")
        self.assertEqual(await auth.get_secret(mealie.SECRET_TOKEN), "MEALIE-TOKEN-12345678")

    async def test_the_password_is_never_stored(self) -> None:
        data = await self.prepare()
        await self.restore(data, PASSPHRASE)
        for path in self.data.iterdir():
            if path.is_file():
                self.assertNotIn(PASSPHRASE.encode(), path.read_bytes(), path.name)


class OpenModeTest(BackupCase):
    async def test_the_owner_profile_comes_back_when_login_is_off(self):
        # Zonder inloggen staat de eigenaar niet in users, maar de app doet alles als OWNER_ID: zijn profiel hoort erbij.
        self.new_data_dir()
        auth.forget_runtime_state()
        with mock.patch.dict(os.environ, {"PASSKEY_AUTH_ENABLED": "false"}):
            client = self.new_client()
            wanted = {"preferredStore": "jumbo", "accent": "#0b62c4", "theme": "dark"}
            self.assertEqual((await client.put("/api/profile/preferences", json=wanted)).status_code, 200)
            with closing(self.connect()) as conn:
                self.assertIsNone(conn.execute("SELECT 1 FROM users WHERE id = ?", (auth.OWNER_ID,)).fetchone())
            response, data = await self.make(client=client)
            self.assertEqual(response.status_code, 200)
            await client.put("/api/profile/preferences", json={"preferredStore": "ah", "accent": "", "theme": "light"})
            job = await self.restore(data, client=client)
            self.assertEqual(job["status"], "done", job)
            self.assertEqual(job["summary"]["skippedProfiles"], 0)
            status = (await client.get("/api/auth/status")).get_json()
            self.assertEqual({key: status[key] for key in wanted}, wanted)

    async def test_a_profile_of_someone_who_is_not_here_is_still_skipped(self):
        self.seed()  # profielen van "owner" en "ghost"
        _, data = await self.make()
        job = await self.restore(data)
        self.assertEqual(job["summary"]["skippedProfiles"], 1)
        with closing(self.connect()) as conn:
            self.assertEqual([row[0] for row in conn.execute("SELECT user_id FROM user_profiles")], [auth.OWNER_ID])


class AccessTest(BackupCase):
    ROUTES = (
        ("get", "/api/backup"),
        ("post", "/api/backup"),
        ("post", "/api/backup/stage"),
        ("delete", "/api/backup/stage/" + "0" * 32),
        ("post", "/api/backup/jobs"),
        ("get", "/api/backup/jobs/latest"),
        ("delete", "/api/backup/jobs/abc"),
        ("post", "/api/backup/uploads"),
        ("put", "/api/backup/uploads/" + "0" * 32),
        ("delete", "/api/backup/uploads/" + "0" * 32),
        ("post", "/api/backup/uploads/" + "0" * 32 + "/stage"),
    )

    async def test_every_route_needs_a_session(self) -> None:
        stranger = self.new_client()
        for method, path in self.ROUTES:
            self.assertEqual((await getattr(stranger, method)(path)).status_code, 401, path)

    async def test_only_the_administrator_may_use_them(self) -> None:
        token = (await self.admin.post("/api/users/invites", json={"username": "anna"})).get_json()["token"]
        anna = self.new_client()
        await anna.post("/api/invites/password", json={"token": token, "password": ANNA})
        for method, path in self.ROUTES:
            self.assertEqual((await getattr(anna, method)(path)).status_code, 403, path)
        self.assertTrue(auth.admin_only("/api/backup/stage"))
        self.assertEqual(list(self.data.glob(".restore-*")), [])


class JobTest(BackupCase):
    async def test_a_job_reports_steps_and_timings(self) -> None:
        self.seed()
        _, data = await self.make()
        job = await self.restore(data)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["phase"], "replacing")
        self.assertIsNotNone(job["checkingSeconds"])
        self.assertIsNotNone(job["replacingSeconds"])
        self.assertEqual(job["summary"]["counts"]["offers"], 2)
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT * FROM backup_jobs").fetchone()
        self.assertEqual(row["status"], "done")

    async def test_progress_counts_the_tables_while_checking(self) -> None:
        self.seed()
        _, data = await self.make()
        plan = backup.prepare(backup.read_file(self._write(data)))
        seen = []
        backup.check_rows(plan, lambda step, steps: seen.append((step, steps)))
        self.assertEqual(seen[0], (1, len(backup.DATA_TABLES)))
        self.assertEqual(seen[-1], (len(backup.DATA_TABLES), len(backup.DATA_TABLES)))

    def _write(self, data: bytes) -> Path:
        path = self.data / "voorbeeld.json"
        path.write_bytes(data)
        return path

    async def test_a_failure_halfway_changes_nothing_and_says_so(self) -> None:
        self.seed()
        await auth.set_secret(mealie.SECRET_TOKEN, "MEALIE-TOKEN-12345678")
        _, data = await self.make(links=True, passphrase=PASSPHRASE)
        self.junk()
        before, settings = self.snapshot(), self.settings()
        staged = (await self.stage(data)).get_json()["token"]
        # Pas na het wissen en invoegen van alle tabellen gaat het mis: de transactie moet alles terugdraaien.
        broken = mock.Mock(spec=backup.Fernet)
        broken.encrypt.side_effect = RuntimeError("stuk")  # bij het opnieuw versleutelen van de koppelingen, binnen de transactie
        with (
            mock.patch.object(auth, "secret_box", new_callable=mock.AsyncMock, return_value=broken),
            self.assertLogs("mealieshopper.backup", "ERROR"),
        ):
            self.assertEqual((await self.start(staged, PASSPHRASE)).status_code, 202)
            job = await self.wait()
        self.assertEqual(job["status"], "failed")
        self.assertIn("niets gewijzigd", job["error"])
        self.assertNotIn("stuk", job["error"])  # de beheerder krijgt een zin, het logboek de fout
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.settings(), settings)
        self.assertEqual(self.staged_files(), [])

    async def test_done_is_part_of_the_swap_so_the_two_cannot_disagree(self) -> None:
        self.seed()
        _, data = await self.make()
        plan = backup.prepare(backup.read_file(self._write(data)))
        prepared = backup.check_rows(plan)
        self.junk()
        before = self.snapshot()

        def refuse(conn, summary):
            raise RuntimeError("het markeren als klaar mislukt")

        with self.assertRaises(RuntimeError):
            backup.replace_everything(plan, prepared, refuse, None)  # een back-up zonder koppelingen: geen sleutel nodig
        self.assertEqual(self.snapshot(), before)  # de gegevens zijn pas vervangen als de klus ook als klaar is gemarkeerd

    async def test_a_refused_file_in_the_job_fails_with_its_reason(self) -> None:
        _, data = await self.make()
        staged = (await self.stage(data)).get_json()["token"]
        path = self.data / (".restore-" + staged)
        path.write_bytes(b"niet meer wat het was")  # het bestand wordt in de klus opnieuw gecontroleerd
        started = await self.start(staged)
        self.assertEqual(started.status_code, 400)
        self.assertEqual(started.get_json()["code"], "not_a_backup")

    async def test_only_one_job_runs_at_a_time(self) -> None:
        now = backup._now()
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO backup_jobs (id, status, phase, started_at, updated_at) VALUES ('lopend', 'running', 'checking', ?, ?)", (now, now)
            )
        staged = (await self.stage((await self.make())[1])).get_json()["token"]
        response = await self.start(staged)
        self.assertEqual((response.status_code, response.get_json()["code"]), (409, "busy"))
        self.assertEqual(self.staged_files(), [".restore-" + staged])  # het bestand blijft voor een nieuwe poging
        self.assertEqual((await self.admin.get("/api/backup/jobs/latest")).get_json()["job"]["status"], "running")

    async def test_a_job_that_lost_its_task_is_reported_as_interrupted(self) -> None:
        old = backup._now()
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO backup_jobs (id, status, phase, started_at, updated_at) VALUES ('weg', 'running', 'replacing', '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00')"
            )
        job = (await self.admin.get("/api/backup/jobs/latest")).get_json()["job"]
        self.assertEqual(job["status"], "failed")
        self.assertIn("onderbroken", job["error"])
        self.assertIn("niets gewijzigd", job["error"])
        self.assertTrue(old)
        # en daarna kan er weer een starten
        self.assertEqual((await self.restore((await self.make())[1]))["status"], "done")

    async def test_a_finished_job_is_shown_until_it_is_dismissed(self) -> None:
        job = await self.restore((await self.make())[1])
        again = (await self.admin.get("/api/backup/jobs/latest")).get_json()["job"]
        self.assertEqual(again["id"], job["id"])
        self.assertEqual((await self.admin.delete(f"/api/backup/jobs/{job['id']}")).status_code, 200)
        self.assertIsNone((await self.admin.get("/api/backup/jobs/latest")).get_json()["job"])
        self.assertEqual((await self.admin.delete("/api/backup/jobs/onbekend")).status_code, 404)

    async def test_a_running_job_cannot_be_dismissed(self) -> None:
        now = backup._now()
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO backup_jobs (id, status, phase, started_at, updated_at) VALUES ('lopend', 'running', 'checking', ?, ?)", (now, now)
            )
        self.assertEqual((await self.admin.delete("/api/backup/jobs/lopend")).status_code, 404)
        self.assertEqual((await self.admin.get("/api/backup/jobs/latest")).get_json()["job"]["status"], "running")

    async def test_the_messages_follow_the_language_of_the_reader(self) -> None:
        _, data = await self.make()
        self.admin.set_cookie("ms_lang", "en")
        response = await self.admin.post("/api/backup/stage", data=b"kapot")
        self.assertIn("not a MealieShopper backup", response.get_json()["error"])
        self.admin.set_cookie("ms_lang", "nl")
        response = await self.admin.post("/api/backup/stage", data=b"kapot")
        self.assertIn("geen MealieShopper-back-up", response.get_json()["error"])

    async def test_the_job_table_is_not_part_of_the_backup_and_survives_a_restore(self) -> None:
        self.assertNotIn("backup_jobs", backup.DATA_TABLES)
        job = await self.restore((await self.make())[1])
        with closing(self.connect()) as conn:
            self.assertEqual(conn.execute("SELECT id FROM backup_jobs").fetchone()["id"], job["id"])


class TaskTest(BackupCase):
    async def test_restore_job_runs_as_a_task_and_reports_progress(self) -> None:
        self.seed()
        _, data = await self.make()
        token: str = (await self.stage(data)).get_json()["token"]
        entered, release = self.gate_after_checking()
        started: ReadResponse = await self.start(token)
        self.assertEqual(started.status_code, 202, started.get_json())
        job_id: str = started.get_json()["id"]
        self.assertTrue(await asyncio.to_thread(entered.wait, 10), "de controle van de rijen is niet begonnen")
        name: str = f"backup-restore-{job_id}"
        self.assertIn(name, tasks.running())
        task: asyncio.Task[Any] = tasks.running()[name]
        self.assertFalse(any(thread.name.startswith("backup-restore-") for thread in threading.enumerate()), "geen eigen thread meer")
        steps: int = len(backup.DATA_TABLES)
        job: dict[str, Any] = await self.current()
        self.assertEqual((job["id"], job["status"], job["phase"], job["step"], job["steps"]), (job_id, "running", "checking", steps, steps))
        release.set()
        job = await self.wait()
        self.assertEqual((job["status"], job["phase"], job["error"]), ("done", "replacing", None))
        self.assertIsNotNone(job["checkingSeconds"])
        self.assertIsNotNone(job["replacingSeconds"])
        await task
        self.assertNotIn(name, tasks.running())
        self.assertEqual(self.staged_files(), [])

    async def test_a_cancelled_restore_marks_the_job_failed(self) -> None:
        self.seed()
        _, data = await self.make()
        self.junk()
        before: dict[str, list[tuple]] = self.snapshot()
        token: str = (await self.stage(data)).get_json()["token"]
        entered, release = self.gate_after_checking()
        job_id: str = (await self.start(token)).get_json()["id"]
        self.assertTrue(await asyncio.to_thread(entered.wait, 10), "de controle van de rijen is niet begonnen")
        task: asyncio.Task[Any] = tasks.running()[f"backup-restore-{job_id}"]
        await tasks.cancel_all()  # wat de app bij het afsluiten doet (after_serving)
        release.set()
        self.assertTrue(task.cancelled())
        job: dict[str, Any] = await self.current()
        self.assertEqual((job["id"], job["status"]), (job_id, "failed"))
        self.assertIn("onderbroken", job["error"])
        self.assertIn("niets gewijzigd", job["error"])
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT error_key, finished_at FROM backup_jobs WHERE id = ?", (job_id,)).fetchone()
        self.assertEqual(row["error_key"], "interrupted")
        self.assertTrue(row["finished_at"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.staged_files(), [])
        # en daarna kan er weer een starten (de poort staat nog open)
        self.assertEqual((await self.restore(data))["status"], "done")

    async def test_an_interrupted_job_whose_swap_still_commits_ends_done_without_an_error(self) -> None:
        # Het afsluiten annuleert de task terwijl de thread van het vervangen nog op zijn schrijfslot wacht. De thread
        # maakt het daarna af: de klus heet dan klaar, zonder de melding "onderbroken, niets gewijzigd".
        self.seed()
        _, data = await self.make()
        self.junk()
        token: str = (await self.stage(data)).get_json()["token"]
        entered, release = threading.Event(), threading.Event()
        original: Callable[..., dict[str, Any]] = backup.replace_everything

        def gated(plan: backup.Plan, prepared: dict[str, Any], on_commit: Callable[..., None], box: Any) -> dict[str, Any]:
            entered.set()
            release.wait(10)
            return original(plan, prepared, on_commit, box)

        patch = mock.patch.object(backup, "replace_everything", gated)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(release.set)
        job_id: str = (await self.start(token)).get_json()["id"]
        self.assertTrue(await asyncio.to_thread(entered.wait, 10), "het vervangen is niet begonnen")
        await tasks.cancel_all()
        job: dict[str, Any] = await self.current()
        self.assertEqual(job["status"], "failed")
        self.assertIn("onderbroken", job["error"])
        release.set()
        deadline: float = time.monotonic() + 10
        while job["status"] != "done" and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            job = await self.current()
        self.assertEqual((job["id"], job["status"], job["error"]), (job_id, "done", None))
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT error_key, error_params FROM backup_jobs WHERE id = ?", (job_id,)).fetchone()
            self.assertIsNone(conn.execute("SELECT 1 FROM ah_lists WHERE id = 'junk'").fetchone(), "de gegevens zijn vervangen")
        self.assertEqual((row["error_key"], row["error_params"]), (None, None))

    async def test_a_cancel_while_a_refusal_is_recorded_still_marks_the_job_interrupted(self) -> None:
        _, data = await self.make()
        token: str = (await self.stage(data)).get_json()["token"]
        recording = asyncio.Event()

        async def stuck(job_id: str, error: backup.BackupError | None) -> None:
            recording.set()
            await asyncio.Event().wait()

        refusal = backup.BackupError("bad_row", table="offers", line=1, error="kapot")
        with mock.patch.object(backup, "check_rows", side_effect=refusal), mock.patch.object(backup, "_fail_job", stuck):
            job_id: str = (await self.start(token)).get_json()["id"]
            await asyncio.wait_for(recording.wait(), 10)
            task: asyncio.Task[Any] = tasks.running()[f"backup-restore-{job_id}"]
            await tasks.cancel_all()
        self.assertTrue(task.cancelled())
        job: dict[str, Any] = await self.current()
        self.assertEqual((job["id"], job["status"]), (job_id, "failed"))
        self.assertIn("onderbroken", job["error"])
        self.assertEqual(self.staged_files(), [])


class StreamTest(BackupCase):
    async def test_stage_rejects_an_oversized_upload_before_reading(self) -> None:
        consumed: list[bytes] = []

        async def body() -> AsyncIterator[bytes]:
            consumed.append(b"{}")
            yield b"{}"

        with self.assertRaises(backup.BackupError) as caught:
            await backup.stage(body(), backup.MAX_STAGE_BYTES + 1)
        self.assertEqual((caught.exception.key, caught.exception.status), ("too_large", 413))
        self.assertEqual(consumed, [], "het lichaam is niet gelezen")
        self.assertEqual(self.staged_files(), [])
        # Via de route: dezelfde melding als JSON, op de Content-Length alleen.
        response: ReadResponse = await self.admin.post(
            "/api/backup/stage",
            data=b"{}",
            headers={"Content-Type": "application/octet-stream", "Content-Length": str(backup.MAX_STAGE_BYTES + 1)},
        )
        self.assertEqual((response.status_code, response.get_json()["code"]), (413, "too_large"))
        self.assertEqual(self.staged_files(), [])

    async def test_stage_streams_without_buffering(self) -> None:
        self.seed()
        _, data = await self.make()
        size: int = 64 * 1024  # groter dan de buffer van een bestand: elk stuk gaat meteen naar schijf
        # Een gewoon JSON-bestand: witruimte erachter mag (zo zijn het tientallen stukken), achter een gzip-bestand niet.
        upload: bytes = self.unpacked(data) + b" " * (2 * 1024 * 1024)
        behind: list[int] = []

        async def body() -> AsyncIterator[bytes]:
            sent: int = 0
            async for chunk in chunks(upload, size):
                staged: list[Path] = list(self.data.glob(".restore-*"))
                if sent:
                    self.assertEqual(len(staged), 1)
                    behind.append(sent - staged[0].stat().st_size)  # wat al gestuurd is maar nog niet op schijf staat
                sent += len(chunk)
                yield chunk

        summary: dict[str, Any] = await backup.stage(body(), None)
        self.assertGreater(len(behind), 30)
        self.assertEqual(max(behind), 0, "elk stuk staat op schijf voor het volgende komt")
        path: Path = self.data / (".restore-" + summary["token"])
        self.assertEqual(path.read_bytes(), upload)
        self.assertEqual(summary["counts"]["offers"], 2)

    async def test_a_chunked_upload_through_the_route_is_written_while_it_arrives(self) -> None:
        self.seed()
        _, data = await self.make()
        upload: bytes = self.unpacked(data) + b" " * (256 * 1024)  # een gewoon JSON-bestand: witruimte erachter mag
        first: bytes = upload[: 128 * 1024]  # groter dan de buffer van een bestand: dit stuk staat meteen op schijf
        async with self.admin.stream("/api/backup/stage", {"Content-Type": "application/octet-stream"}) as connection:
            await connection.send(first)
            deadline: float = time.monotonic() + 5
            arrived: list[Path] = []
            while time.monotonic() < deadline:
                arrived = [path for path in self.data.glob(".restore-*") if path.stat().st_size == len(first)]
                if arrived:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(arrived), 1, "het eerste stuk staat op schijf voor de rest binnen is")
            await connection.send(upload[len(first) :])
            await connection.send_complete()
        response = await connection.as_response()
        self.assertEqual(response.status_code, 200, await response.get_data())
        summary: dict[str, Any] = await response.get_json()
        self.assertEqual((self.data / (".restore-" + summary["token"])).read_bytes(), upload)
        self.assertEqual(summary["counts"]["offers"], 2)

    async def test_a_stalled_upload_through_the_route_answers_408(self) -> None:
        self.app.config["BODY_TIMEOUT"] = 0.2
        async with self.admin.stream("/api/backup/stage", {"Content-Type": "application/octet-stream"}) as connection:
            await connection.send(b'{"format": "mealieshopper-backup"')  # en daarna niets meer
        response = await connection.as_response()
        self.assertEqual(response.status_code, 408)
        self.assertEqual(self.staged_files(), [])

    async def test_a_slow_upload_that_keeps_arriving_is_not_cut_off(self) -> None:
        """BODY_TIMEOUT geldt voor de stilte tussen twee stukken, niet voor het hele lichaam: een groot bestand over een
        trage verbinding komt erdoor, zolang er iets binnenkomt."""
        self.app.config["BODY_TIMEOUT"] = 0.2
        self.seed()
        _, data = await self.make()
        size: int = len(data) // 6 + 1
        started: float = time.monotonic()
        async with self.admin.stream("/api/backup/stage", {"Content-Type": "application/octet-stream"}) as connection:
            for start in range(0, len(data), size):
                await connection.send(data[start : start + size])
                await asyncio.sleep(0.1)  # samen ruim langer dan BODY_TIMEOUT, elk gat korter
            await connection.send_complete()
        response = await connection.as_response()
        self.assertGreater(time.monotonic() - started, 0.4)
        self.assertEqual(response.status_code, 200, await response.get_data())
        self.assertEqual((await response.get_json())["counts"]["offers"], 2)

    async def test_a_backup_download_has_no_response_timeout(self) -> None:
        """Een grote back-up over een trage verbinding: RESPONSE_TIMEOUT mag het streamen niet stil afbreken."""
        self.seed()
        self.app.config["RESPONSE_TIMEOUT"] = 0  # breekt elk antwoord af dat niet in een keer klaar is
        response, data = await self.make()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(data), int(response.headers["Content-Length"]), (len(data), response.headers))
        self.assertEqual(self.document(data)["format"], "mealieshopper-backup", data[:80])

    async def test_a_stalled_upload_gives_up_after_the_body_timeout(self) -> None:
        async def stalled() -> AsyncIterator[bytes]:
            yield b'{"format"'
            await asyncio.Event().wait()

        with self.assertRaises(RequestTimeout):
            await backup.stage(uploads.read_while_arriving(stalled(), 0.05), None)
        self.assertEqual(self.staged_files(), [])


class BodyLimitTest(BackupCase):
    async def test_restore_upload_up_to_the_backup_limit_is_accepted(self) -> None:
        # Quart weigert standaard alles boven 16 MiB met 413. Een bestand van precies de back-upgrens moet erdoor: het is geen
        # geldige back-up, dus de validator mag 400 geven, maar de aanvraag mag niet al bij de lichaamsgrens stranden.
        # Het lichaam komt in stukken van 1 MiB, zoals een server het aflevert (hypercorn: hooguit 64 KB per keer), en elk stuk
        # staat op schijf voor het volgende komt. In een keer (`self.stage`) kopieert Quart de hele 200 MB op de event loop
        # (`bytes(self._data)` in `Body.__anext__`): dat hield hem op een runner van GitHub langer dan 100 ms vast (2026-11-14).
        piece: bytes = bytes(1024 * 1024)
        total: int = backup.MAX_STAGE_BYTES
        headers: dict[str, str] = {"Content-Type": "application/octet-stream", "Content-Length": str(total)}
        async with self.admin.stream("/api/backup/stage", headers) as connection:
            sent: int = 0
            while sent < total:
                await connection.send(piece[: total - sent])
                sent = min(total, sent + len(piece))
                await self.wait_until_staged(sent)
            await connection.send_complete()
        response = await connection.as_response()
        self.assertNotEqual(response.status_code, 413, (await response.get_data())[:200])
        self.assertLess(response.status_code, 500)

    async def test_a_large_chunk_is_written_in_pieces_with_a_turn_for_the_loop_between(self) -> None:
        # De testclient levert een back-up van 200 MB als een stuk: in een keer geschreven hield dat de loop 469 ms vast
        # (volledige run op 3.15, 2026-11-14). Elk deel is hoogstens STAGE_PIECE_BYTES, tussen de delen draait de loop door.
        chunk: bytes = bytes(range(256)) * (3 * backup.STAGE_PIECE_BYTES // 256) + b"x"
        turns: list[int] = [0]

        async def count_turns() -> None:
            while True:
                turns[0] += 1
                await asyncio.sleep(0)

        handle: TurnRecordingFile = TurnRecordingFile(turns)
        counter: asyncio.Task[None] = asyncio.create_task(count_turns())
        try:
            await asyncio.sleep(0)
            await backup._write_in_pieces(handle, chunk)
        finally:
            counter.cancel()
        self.assertEqual(handle.getvalue(), chunk)
        self.assertEqual([size for size, _ in handle.pieces], [backup.STAGE_PIECE_BYTES] * 3 + [1])
        seen: list[int] = [turn for _, turn in handle.pieces]
        self.assertEqual(seen, sorted(set(seen)), "de loop kreeg geen beurt tussen twee delen")


class TurnRecordingFile(io.BytesIO):
    """Een bestand in het geheugen dat per `write` de grootte en de beurt van de loop op dat moment onthoudt."""

    def __init__(self, turns: list[int]) -> None:
        super().__init__()
        self.turns: list[int] = turns
        self.pieces: list[tuple[int, int]] = []

    def write(self, data: Any) -> int:
        self.pieces.append((len(data), self.turns[0]))
        return super().write(data)


class PageTest(unittest.TestCase):
    HTML = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    JS = (ROOT / "static" / "backup.js").read_text(encoding="utf-8")
    UPLOAD_JS = (ROOT / "static" / "upload.js").read_text(encoding="utf-8")

    def test_the_card_has_a_live_progress_block_and_loads_after_app_js(self) -> None:
        self.assertRegex(self.HTML, r'<div class="backup-progress" id="backup-progress" role="status" hidden>')
        self.assertIn("<progress", self.HTML)
        self.assertLess(self.HTML.index("filename='app.js'"), self.HTML.index("filename='backup.js'"))
        for element in ("backup-make", "backup-file", "backup-restore", "backup-discard", "backup-confirm", "backup-links"):
            self.assertIn(f'id="{element}"', self.HTML)

    def test_the_parts_are_lists_the_screen_builds_from_the_server_and_the_file_input_takes_gzip(self) -> None:
        for element in (
            "backup-parts",
            "backup-restore-parts",
            "backup-parts-all",
            "backup-parts-none",
            "backup-restore-parts-all",
            "backup-restore-parts-none",
        ):
            self.assertIn(f'id="{element}"', self.HTML)
        self.assertRegex(self.HTML, r'<input class="input" id="backup-file" type="file" accept="[^"]*\.gz[^"]*\.json[^"]*"')
        # Geen vaste lijst van onderdelen in het scherm: een onderdeel erbij komt uit GET /api/backup (`parts`).
        for part in backup.PARTS:
            self.assertNotIn(f'"{part}"', self.JS, part)
        self.assertIn("backupState.info?.parts", self.JS)
        for part in backup.PARTS:  # en de oude vaste vinkjes zijn weg
            self.assertNotIn(f'id="backup-{part}"', self.HTML)
        self.assertIn("ms:languagechange", self.JS, "een andere taal bouwt de lijsten opnieuw, met dezelfde vinkjes")

    def test_the_download_is_a_gzip_file_for_the_browser_too(self) -> None:
        self.assertIn("application/gzip", self.JS)
        self.assertIn("mealieshopper-backup.json.gz", self.JS)
        self.assertNotIn("application/json", self.JS.split("backupMake")[1].split("backupChoices")[0])
        self.assertIn("X-Backup-Raw-Bytes", self.JS)

    def test_nothing_chosen_is_stopped_on_the_screen_before_the_server_is_asked(self) -> None:
        for key in ("backup.nothing_selected", "backup.nothing_to_restore"):
            self.assertIn(key, self.JS)

    def test_the_screen_follows_the_contract(self) -> None:
        # Alleen een balk vullen die zijn totaal kent, de klus op de server volgen en niet herladen als wegklikken mislukt.
        for needle in ("/api/backup/stage", "/api/backup/jobs/latest", "Content-Length", "dismissed", "BACKUP_POLL_MS"):
            self.assertIn(needle, self.JS)
        # Het bestand gaat in stukken (upload.js), met een balk per verstuurde byte en een tijdslimiet per stuk.
        self.assertIn('uploadInChunks(file, "/api/backup/uploads"', self.JS)
        for needle in (
            "XMLHttpRequest",
            "upload.onprogress",
            "request.timeout",
            "stall: UPLOAD_STALL_MS",
            "request.abort()",
            "status === 409",
            "408",
            "/stage`",
        ):
            self.assertIn(needle, self.UPLOAD_JS)
        self.assertLess(self.HTML.index("filename='app.js'"), self.HTML.index("filename='upload.js'"))
        self.assertLess(self.HTML.index("filename='upload.js'"), self.HTML.index("filename='backup.js'"))
        self.assertLess(self.HTML.index("filename='upload.js'"), self.HTML.index("filename='price_archive.js'"))
        self.assertNotIn("setInterval", self.JS)
        self.assertNotIn("file.text()", self.JS)  # het bestand wordt op de server gecontroleerd, niet in de browser

    def test_the_system_tab_opens_the_card(self) -> None:
        self.assertIn('"settings-system" && typeof loadBackup === "function"', (ROOT / "static" / "app.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
