"""De volumedatabase (`tests/volume.py`): een database op de schaal van productie, en wat de app er bij die omvang mee doet.

Drie soorten tests:

- de generator zelf: dezelfde rijen bij elke run, en de aantallen van productie;
- de vastgelegde antwoorden (`tests/golden/volume.json`): wat de app nu antwoordt, als SHA-256 van het antwoord in JSON met
  gesorteerde sleutels. Het werk aan de event loop mag de antwoorden niet veranderen. `MEALIESHOPPER_GOLDEN=write` schrijft
  het bestand opnieuw in plaats van te vergelijken;
- de stilstanden: elke zware aanvraag laat de event loop nergens langer dan `loop_watch.LIMIT` stilstaan (`quiet`). Wat dat
  nu nog wel doet, staat op `xfail` met de taak die het oplost.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import gc
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from unittest import mock

import helpers
import httpx
import loop_watch
import pytest
import volume
from quart import Quart, Response

from mealieshopper import (
    ah,
    ah_orders,
    ah_price_index,
    ai_match,
    ai_review,
    auth,
    backup,
    compute,
    gc_watch,
    image_cache,
    line_offers,
    loop_guard,
    loose_names,
    mcp,
    name_keys,
    offer_categories,
    offers,
    offers_schedule,
    price_archive,
    price_archive_export,
    prices,
    product_images,
    tasks,
)
from mealieshopper import app as app_module
from mealieshopper.app import create_app

if TYPE_CHECKING:  # niet in de module zelf: pytest zou de klasse `Test...` als test willen verzamelen
    from quart.typing import TestClientProtocol

T = TypeVar("T")

GOLDEN_FILE: Path = Path(__file__).parent / "golden" / "volume.json"
GOLDEN_REQUESTS: dict[str, str] = {
    "offers_ah": "/api/offers?store=ah&week=2026-11-09",
    "offers_jumbo": "/api/offers?store=jumbo&week=2026-11-09",
    "offers_picnic": "/api/offers?store=picnic&week=2026-11-09",
    "offers_crisp": "/api/offers?store=crisp&week=2026-11-09",
    "offers_lidl": "/api/offers?store=lidl&week=2026-11-09",
    "offers_aldi": "/api/offers?store=aldi&week=2026-11-09",
    "offer_history": "/api/offers/history?limit=200",
    "offer_history_kaas": "/api/offers/history?q=kaas&limit=50",
    "price_history_ah": "/api/prices/history?store=ah",
    "price_history_ah_melk": "/api/prices/history?store=ah&q=melk",
    "price_history_ah_bought": "/api/prices/history?store=ah&bought=1",
    "price_history_jumbo": "/api/prices/history?store=jumbo",
}
# Zo lang krijgt de bewakerthread om een stilstand te melden. Ruimer dan in test_loop_watch.py: na een zware aanvraag moet de
# bewaker eerst de GIL terugkrijgen, en een melding die na `settle` komt, ziet `quiet` niet.
SETTLE_SECONDS: float = 0.15


def _rows(path: Path, table: str) -> list[tuple[object, ...]]:
    """Alle rijen van een tabel, op volgorde, om twee databases te vergelijken."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return sorted(conn.execute(f"SELECT * FROM {table}").fetchall(), key=repr)


def test_the_generator_is_deterministic(tmp_path: Path) -> None:
    first: Path = tmp_path / "a"
    second: Path = tmp_path / "b"
    volume.build(first, scale=0.01)
    volume.build(second, scale=0.01)
    for table in volume.TABLES:
        found: list[tuple[object, ...]] = _rows(first / volume.DB_NAME, table)
        assert found, table
        assert found == _rows(second / volume.DB_NAME, table), table


@pytest.mark.volume  # bouwt de volledige volumedatabase (`volume_template`)
def test_the_generator_reaches_the_sizes(volume_template: Path) -> None:
    counted: dict[str, int] = volume.counts(volume_template / volume.DB_NAME)
    for name, wanted in volume.SIZES.items():
        assert abs(counted[name] - wanted) <= 0.02 * wanted, (
            name,
            counted[name],
            wanted,
        )


# --- de vastgelegde antwoorden ----------------------------------------------------------------------------------------


def answer_digest(answer: Any) -> str:
    """De SHA-256 van een antwoord als JSON met gesorteerde sleutels. Het antwoord heeft geen waarde die per run verschilt: de
    klok staat vast (`volume.freeze_clock`) en de database ook, dus er hoeft niets uit."""
    text: str = json.dumps(answer, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _recorded() -> dict[str, str]:
    return json.loads(GOLDEN_FILE.read_text(encoding="utf-8")) if GOLDEN_FILE.exists() else {}


def _record(name: str, digest: str) -> None:
    recorded: dict[str, str] = _recorded()
    recorded[name] = digest
    GOLDEN_FILE.parent.mkdir(exist_ok=True)
    GOLDEN_FILE.write_text(json.dumps(recorded, indent=2, sort_keys=True) + "\n", encoding="utf-8")


@pytest.mark.volume
@pytest.mark.parametrize("name", sorted(GOLDEN_REQUESTS))
async def test_the_answer_is_unchanged(volume_client: TestClientProtocol, name: str, tmp_path: Path) -> None:
    response = await volume_client.get(GOLDEN_REQUESTS[name])
    assert response.status_code == 200
    answer: Any = await response.get_json()
    digest: str = answer_digest(answer)
    if os.environ.get("MEALIESHOPPER_GOLDEN") == "write":
        _record(name, digest)
        return
    expected: str | None = _recorded().get(name)
    if digest != expected:
        saved: Path = tmp_path / f"{name}.json"
        saved.write_text(
            json.dumps(answer, sort_keys=True, indent=1, ensure_ascii=False),
            encoding="utf-8",
        )
        pytest.fail(f"Het antwoord op {GOLDEN_REQUESTS[name]} is veranderd ({digest}, vastgelegd {expected}): zie {saved}")


# --- stilstanden ------------------------------------------------------------------------------------------------------


async def settle() -> None:
    """Wacht tot de bewaker een stilstand van zojuist heeft gemeld: hij meldt pas als de loop weer antwoordt, vanuit zijn
    eigen thread. Dus de loop een keer laten draaien en de thread even de tijd geven."""
    await asyncio.sleep(0)
    await asyncio.sleep(SETTLE_SECONDS)


def _too_long(stalls: list[loop_guard.Stall]) -> list[loop_guard.Stall]:
    """Elke stilstand boven de grens telt, ook zonder regel van de app: een rekenthread die de GIL vasthoudt, houdt de loop net
    zo goed tegen."""
    return [stall for stall in stalls if stall.seconds > loop_watch.LIMIT]


async def quiet(
    action: Callable[[], Awaitable[T]],
    attempts: int = 3,
    prepare: Callable[[], Awaitable[None]] | None = None,
) -> T:
    """Voert `action` uit en faalt als de event loop daarbij langer dan `loop_watch.LIMIT` stilstond.

    Bij een stilstand draait `action` opnieuw, tot `attempts` keer: een stilstand door de code herhaalt zich, een hik van de
    machine niet. De test faalt pas als elke poging een stilstand had, met `describe()` van elke stilstand per poging en de
    lange rondes van de GC in die poging (`loop_watch.GC`): die houden de GIL vast en staan op geen stack. `prepare`
    loopt voor elke poging buiten de meting (zoals het koud maken: een grote catalogus opruimen houdt de loop zelf even vast).
    Wat `quiet` meet, haalt het zelf uit de bewaker (`loop_watch.drain`): de controle na de test ziet het niet nog eens.
    """
    seen: list[list[loop_guard.Stall]] = []
    collected: list[list[gc_watch.Collection]] = []
    for _ in range(attempts):
        if prepare is not None:
            await prepare()
            await settle()
        loop_watch.drain()
        loop_watch.GC.drain()
        result: T = await action()
        await settle()
        stalls: list[loop_guard.Stall] = _too_long(loop_watch.drain())
        if not stalls:
            return result
        seen.append(stalls)
        collected.append(loop_watch.GC.drain())
    lines: list[str] = [f"De event loop stond in alle {attempts} pogingen langer dan {round(loop_watch.LIMIT * 1000)} ms stil:"]
    for number, stalls in enumerate(seen, 1):
        lines += [f"  poging {number}:"] + [f"    {stall.describe()}" for stall in stalls]
        lines += [f"    {collection.describe()}" for collection in collected[number - 1]]
    pytest.fail("\n".join(lines), pytrace=False)


def _execute(path: Path, sql: str) -> None:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(sql)
        conn.commit()


def cold(data_dir: Path) -> Callable[[], Awaitable[None]]:
    """Maakt de aanbiedingen en de prijsgeschiedenis koud, zoals na een synchronisatie: geen catalogus in `prices._CATALOGUES`
    en een nieuwe versie van de catalogus. Die versie staat in de ETag van /api/offers, dus ook de cache van de app heeft
    dan niets. De database wordt in een thread bijgewerkt."""

    async def prepare() -> None:
        prices._CATALOGUES.clear()
        await asyncio.to_thread(
            _execute,
            data_dir / volume.DB_NAME,
            "UPDATE catalogue_versions SET products = products + 1",
        )

    return prepare


def new_sync(data_dir: Path) -> Callable[[], Awaitable[None]]:
    """Een nieuwe synchronisatietijd van de aanbiedingen zonder dat de catalogus verandert (`offers_meta` hoort er niet bij):
    de cache van /api/offers heeft dan niets, de catalogus blijft warm."""
    counter: list[int] = [0]

    async def prepare() -> None:
        counter[0] += 1
        stamp: str = f"2026-11-13T05:{counter[0]:02d}:00+00:00"
        await asyncio.to_thread(
            _execute,
            data_dir / volume.DB_NAME,
            f"UPDATE offers_meta SET synced_at = '{stamp}'",
        )

    return prepare


async def _get(client: TestClientProtocol, path: str) -> Any:
    response = await client.get(path)
    assert response.status_code == 200, path
    return await response.get_json()


def stalls_until(task: str) -> pytest.MarkDecorator:
    """`xfail` voor een aanvraag die nu nog stilstaat, tot `task` dat oplost. Alleen de melding van `quiet`
    (`pytest.fail`) telt als verwacht: een kapotte fixture, een 500 of een `KeyError` is een gewone fout, en een test die
    niet meer stilstaat wordt rood (`strict`)."""
    return pytest.mark.xfail(strict=True, raises=pytest.fail.Exception, reason=task)


# De catalogus (taak 7) en het oordeel (taak 8) staan niet meer stil: geen winkel heeft nog een markering.
COLD_STALLS: dict[str, Any] = {}
COLD_STORES: list[Any] = [pytest.param(store, marks=COLD_STALLS.get(store, ())) for store in ("ah", "jumbo", "picnic", "lidl", "aldi")]


@pytest.mark.volume
@pytest.mark.parametrize("store", COLD_STORES)
async def test_cold_offers_do_not_stall(volume_dir: Path, store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app: Quart = create_app()
    with frozen_like_production(monkeypatch):
        async with app.test_app() as test_app:
            client: TestClientProtocol = test_app.test_client()
            answer: Any = await quiet(
                lambda: _get(client, f"/api/offers?store={store}&week=2026-11-09"),
                prepare=cold(volume_dir),
            )
    assert answer["offers"]


@pytest.mark.volume
async def test_warm_offers_do_not_stall(volume_client: TestClientProtocol, volume_dir: Path) -> None:
    await _get(volume_client, "/api/offers?store=ah&week=2026-11-09")  # de catalogus opbouwen
    answer: Any = await quiet(
        lambda: _get(volume_client, "/api/offers?store=ah&week=2026-11-09"),
        prepare=new_sync(volume_dir),
    )
    assert answer["offers"]


def built(data_dir: Path, store: str) -> Callable[[], Awaitable[None]]:
    """Koud zoals `cold`, maar met de catalogus van `store` daarna alweer gebouwd (buiten de meting): wat er dan nog gemeten
    wordt, is het oordeel, de geschiedenis van de lijnacties en de JSON van de lijst. Het bouwen van de catalogus zelf is
    taak 7, en het oordeel doet het werk van een nieuwe catalogus (de lijnindex zoekt elk categoriewoord een keer uit)."""
    make_cold: Callable[[], Awaitable[None]] = cold(data_dir)

    async def prepare() -> None:
        await make_cold()
        await prices.warm_catalogues([store], today=volume.TODAY)

    return prepare


@pytest.mark.volume
@pytest.mark.parametrize("store", ("ah", "jumbo"))
async def test_judging_with_a_built_catalogue_does_not_stall(volume_client: TestClientProtocol, volume_dir: Path, store: str) -> None:
    answer: Any = await quiet(
        lambda: _get(volume_client, f"/api/offers?store={store}&week=2026-11-09"),
        prepare=built(volume_dir, store),
    )
    assert answer["offers"]


@pytest.mark.volume
@pytest.mark.parametrize("query", ("store=ah", "store=ah&q=melk", "store=ah&bought=1"))
async def test_price_history_with_a_built_catalogue_does_not_stall(volume_client: TestClientProtocol, volume_dir: Path, query: str) -> None:
    answer: Any = await quiet(
        lambda: _get(volume_client, f"/api/prices/history?{query}"),
        prepare=built(volume_dir, "ah"),
    )
    assert answer["products"]


@pytest.mark.volume
async def test_the_offers_body_is_serialised_once(
    volume_client: TestClientProtocol,
) -> None:
    path: str = "/api/offers?store=ah&week=2026-11-09"
    with mock.patch.object(app_module, "json_bytes", wraps=app_module.json_bytes) as spy:
        first: Response = await volume_client.get(path)
        second: Response = await volume_client.get(path)
    assert first.status_code == second.status_code == 200
    assert spy.call_count == 1
    assert await first.get_data() == await second.get_data()


# Een kleine lijst met een oordeel, een prijs per eenheid en tekens buiten ASCII. Wat de route ervoor gaf (met `jsonify`, voor
# taak 8): de SHA-256 van het lichaam, byte voor byte, de lengte en de Content-Type.
SMALL_OFFERS: list[dict[str, Any]] = [
    {
        "id": "101",
        "title": "AH Crème fraîche",
        "brand": "AH",
        "unitSize": "200 ml",
        "price": 1.19,
        "priceBefore": 1.59,
        "promoLabel": "25% korting",
        "validFrom": "2026-11-09",
        "validUntil": "2026-11-15",
        "category": "zuivel",
    },
    {
        "id": "102",
        "title": "Paté de campagne",
        "brand": "Délifrance",
        "unitSize": "150 g",
        "price": 2.0,
        "priceBefore": None,
        "promoLabel": "2 voor 4.00",
        "validFrom": "2026-11-09",
        "validUntil": "2026-11-15",
    },
    {
        "id": "103",
        "title": "AH Rundergehakt",
        "brand": "AH",
        "unitSize": "500 g",
        "price": 4.99,
        "priceBefore": 6.49,
        "promoLabel": "1+1 gratis",
        "validFrom": "2026-11-02",
        "validUntil": None,
    },
]
SMALL_OBSERVED: list[dict[str, Any]] = [
    {
        "id": "101",
        "title": "AH Crème fraîche",
        "brand": "AH",
        "unitSize": "200 ml",
        "price": 1.49,
    },
    {
        "id": "103",
        "title": "AH Rundergehakt",
        "brand": "AH",
        "unitSize": "500 g",
        "price": 6.29,
    },
]
SMALL_BODY_SHA256: str = "e6db0ad545ade72d9e460829e62c61d0d78cbbc1eb39b76982c77c2f1b0a5cee"
SMALL_BODY_LENGTH: int = 3893
SMALL_CONTENT_TYPE: str = "application/json"


SMALL_HEADERS: dict[str, str] = {  # zonder de ETag, die per run verschilt (het token van de catalogus)
    "content-type": "application/json",
    "content-length": "3893",
    "cache-control": "private, no-cache",
    "vary": "Accept-Encoding",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
}
SMALL_PATH: str = "/api/offers?store=ah&week=2026-11-09"


async def small_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """De kleine lijst (`SMALL_OFFERS`) in de datamap, met de klok op `volume.TODAY` en zonder inloggen."""
    monkeypatch.setenv("PASSKEY_AUTH_ENABLED", "false")
    volume.freeze_clock(monkeypatch)
    await prices.record("ah", SMALL_OBSERVED, now="2026-11-01T08:00:00+00:00")
    with mock.patch.dict(offers.FETCHERS, {"ah": lambda: helpers.returned(SMALL_OFFERS)}):
        await offers.sync("ah")


async def test_the_offers_response_is_the_same_json_as_jsonify(client: TestClientProtocol, monkeypatch: pytest.MonkeyPatch) -> None:
    await small_list(monkeypatch)
    response: Response = await client.get(SMALL_PATH)
    body: bytes = await response.get_data()
    assert response.status_code == 200
    assert response.headers["Content-Type"] == SMALL_CONTENT_TYPE
    assert response.headers["Content-Length"] == str(SMALL_BODY_LENGTH)
    assert {name.lower(): value for name, value in response.headers.items() if name.lower() != "etag"} == SMALL_HEADERS
    # wat de digest vastlegt: ensure_ascii, gesorteerde sleutels zonder spaties, een regeleinde, en een lijst met oordeel
    assert b"Cr\\u00e8me fra\\u00eeche" in body and b'"verdict":{' in body
    assert body.startswith(b'{"categories":') and body.endswith(b"}\n")
    assert (hashlib.sha256(body).hexdigest(), len(body)) == (
        SMALL_BODY_SHA256,
        SMALL_BODY_LENGTH,
    )


async def test_an_error_in_the_json_reaches_the_request_and_is_not_kept(client: TestClientProtocol, monkeypatch: pytest.MonkeyPatch) -> None:
    # Review Focus 1: de aanvraag krijgt de fout, de cache bewaart hem niet en de volgende aanvraag rekent opnieuw
    await small_list(monkeypatch)
    with mock.patch.object(app_module, "json_bytes", side_effect=TypeError("stuk")):
        failed: Response = await client.get(SMALL_PATH)
    assert failed.status_code == 424
    # een programmeerfout staat in het log, de gebruiker krijgt de algemene tekst (error_message.shown)
    assert (await failed.get_json())["error"] == "Aanbiedingen laden mislukt"
    with mock.patch.object(app_module, "json_bytes", wraps=app_module.json_bytes) as spy:
        again: Response = await client.get(SMALL_PATH)
    assert again.status_code == 200
    assert spy.call_count == 1
    assert hashlib.sha256(await again.get_data()).hexdigest() == SMALL_BODY_SHA256


async def test_a_request_that_goes_away_leaves_the_whole_list(client: TestClientProtocol, monkeypatch: pytest.MonkeyPatch) -> None:
    # Review Focus 2: de eerste aanvraag gaat weg terwijl de JSON wordt gemaakt, de tweede krijgt de hele lijst, en de cache
    # heeft daarna de hele lijst (de derde rekent niets meer)
    await small_list(monkeypatch)
    started: threading.Event = threading.Event()
    release: threading.Event = threading.Event()
    real: Callable[[Any], bytes] = app_module.json_bytes

    def slow(data: Any) -> bytes:
        started.set()
        release.wait(5)
        return real(data)

    with mock.patch.object(app_module, "json_bytes", side_effect=slow) as spy:
        first: asyncio.Task[Response] = asyncio.ensure_future(client.get(SMALL_PATH))
        assert await asyncio.to_thread(started.wait, 5)
        second: asyncio.Task[Response] = asyncio.ensure_future(client.get(SMALL_PATH))
        await asyncio.sleep(0.05)
        first.cancel()
        release.set()
        answer: Response = await second
        third: Response = await client.get(SMALL_PATH)
    assert first.cancelled()
    assert answer.status_code == third.status_code == 200
    assert spy.call_count == 1
    for response in (answer, third):
        assert hashlib.sha256(await response.get_data()).hexdigest() == SMALL_BODY_SHA256


@pytest.mark.volume  # geen xfail: sinds 4.26.0 leest de pagina alleen de rijen van zijn producten, en staat hij niet stil
async def test_offer_history_does_not_stall(volume_client: TestClientProtocol) -> None:
    answer: Any = await quiet(lambda: _get(volume_client, "/api/offers/history?limit=200"))
    assert answer["products"]


PRICE_QUERIES: tuple[str, ...] = (
    "store=ah",
    "store=ah&q=melk",
    "store=ah&bought=1",
    "store=jumbo",
)
# Koud: de catalogus (taak 7) en de lijnacties van de pagina (taak 8) staan niet meer stil.
PRICE_STALLS: dict[str, Any] = {}


@pytest.mark.volume
@pytest.mark.parametrize(
    "query",
    [pytest.param(query, marks=PRICE_STALLS.get(query, ())) for query in PRICE_QUERIES],
)
async def test_price_history_does_not_stall(volume_client: TestClientProtocol, volume_dir: Path, query: str) -> None:
    answer: Any = await quiet(
        lambda: _get(volume_client, f"/api/prices/history?{query}"),
        prepare=cold(volume_dir),
    )
    assert answer["products"]


@contextlib.contextmanager
def frozen_like_production(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """De app bevriest na haar start wat er dan leeft (`gc_watch.freeze_after_start`), zoals buiten de tests. Hier zit de rest van
    de suite daar ook in, zoals in productie alles van de start. Na de test gaat het weer los (`gc.unfreeze`)."""
    monkeypatch.setenv(gc_watch.FREEZE_ENV, "true")
    try:
        yield
    finally:
        gc.unfreeze()


@pytest.mark.volume
async def test_startup_warming_does_not_stall(volume_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app: Quart = create_app()
    with frozen_like_production(monkeypatch):
        async with app.test_app():

            async def warm_at_start() -> None:
                """Wat `before_serving` buiten de tests start (`warm_at_start` in app.py)."""
                await prices.warm_catalogues()
                await app.extensions["mealieshopper_warm_offers"]()

            await quiet(warm_at_start, prepare=cold(volume_dir))


@pytest.mark.volume
async def test_two_cold_requests_build_the_catalogue_once(volume_dir: Path) -> None:
    # De versie van de catalogus staat vast voordat de twee aanvragen haar lezen.
    async with prices._connect() as conn:
        await prices._catalogue_version(conn, "ah")
    with mock.patch.object(prices, "_build_catalogue", wraps=prices._build_catalogue) as built:
        await asyncio.gather(
            prices.annotate("ah", [], today=volume.TODAY),
            prices.annotate("ah", [], today=volume.TODAY),
        )
    assert built.call_count == 1


@pytest.mark.volume
async def test_building_the_catalogue_does_not_stall(volume_dir: Path) -> None:
    await quiet(
        lambda: prices.warm_catalogues(["ah"], today=volume.TODAY),
        prepare=cold(volume_dir),
    )


def _pending_products(path: Path) -> int:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return int(conn.execute("SELECT count(*) FROM shared_price_dirty WHERE store='ah' AND kind='product'").fetchone()[0])


@pytest.mark.volume
async def test_draining_a_bulk_write_of_the_shared_read_model_does_not_stall(volume_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Het leesmodel van de gedeelde prijzen (`shared_price_dirty`) op de schaal van productie. Na een synchronisatie van de
    aanbiedingen (elk product van `offers`) en een prijs van een op de tien producten met prijzen werkt een aanvraag die
    producten af, zonder dat de event loop stilstaat, en daarna is het leesmodel klaar. Ook het afwerken op de achtergrond
    boven de aanvraaggrens van 2048 producten valt binnen de meting. De bouw vooraf loopt buiten de meting."""
    from mealieshopper import shared_price_dirty, shared_price_overlay

    monkeypatch.setenv("MEALIESHOPPER_SHARED_PRICES", "true")

    async def bulk_write() -> None:
        await asyncio.to_thread(_execute, volume_dir / volume.DB_NAME, "UPDATE offers SET position=position WHERE store='ah'")
        await asyncio.to_thread(
            _execute,
            volume_dir / volume.DB_NAME,
            "UPDATE price_observations SET price=price WHERE rowid IN (SELECT max(rowid) FROM price_observations WHERE store='ah' "
            "GROUP BY product_id HAVING abs(random()) % 10 = 0)",
        )
        assert await asyncio.to_thread(_pending_products, volume_dir / volume.DB_NAME) >= len(items)

    async def annotate_and_drain() -> None:
        await prices.annotate("ah", [dict(item) for item in items], volume.TODAY)
        await shared_price_dirty.drained("ah")

    app: Quart = create_app()
    with frozen_like_production(monkeypatch):
        async with app.test_app():
            await shared_price_overlay.prepare("ah")
            items: list[dict[str, Any]] = (await offers.load("ah", volume.TODAY))["offers"]
            assert items
            await quiet(annotate_and_drain, prepare=bulk_write)
            async with prices._connect() as conn:
                assert await shared_price_dirty.ready(conn, "ah", "", volume.TODAY)
                assert not await conn.execute_fetchall("SELECT 1 FROM shared_price_dirty WHERE store='ah' LIMIT 1")


class _Wrapper:
    """Zoals hypercorn 0.18 `ProtocolWrapper`: zijn `send` is een gebonden methode van de server."""

    def __init__(self, send: Callable[[object], None]) -> None:
        self.send: Callable[[object], None] = send


class _Server:
    """Zoals hypercorn 0.18 `TCPServer`: `protocol` wijst naar de wrapper en de wrapper terug naar de server, een kring die bij
    het sluiten niemand breekt. Alleen een volle ronde van de GC ruimt hem op, en dan telt `removed` hem."""

    removed: int = 0

    def __init__(self) -> None:
        self.protocol: _Wrapper = _Wrapper(self.protocol_send)

    def protocol_send(self, event: object) -> None:
        del event

    def __del__(self) -> None:
        _Server.removed += 1


def _dead_cycles_in_the_old_generation(count: int) -> None:
    """`count` gesloten verbindingen als afval in generatie 2: eerst levend naar generatie 2 (een ronde over de jonge
    generaties), dan los. Alleen een volle ronde ruimt zo'n kring op."""
    servers: list[_Server] = [_Server() for _ in range(count)]
    gc.collect(1)
    del servers


PRODUCT_CHANGE: str = (
    "UPDATE price_observations SET title = title || ' (nieuw)' WHERE rowid = (SELECT MIN(rowid) FROM price_observations WHERE store = 'ah')"
)
PLANTED: int = 500  # gesloten verbindingen per ronde, elk vijf objecten die de GC volgt


@pytest.mark.volume
async def test_rebuilds_do_not_freeze_dead_cycles(volume_client: TestClientProtocol, volume_dir: Path) -> None:
    # Review van taak 9b: gc.collect(1) en gc.freeze() bij een bouw bevroren ook dode kringen uit generatie 2, voor de rest van
    # het proces. Sinds taak 9c bevriest een bouw niets meer: dit houdt dat zo.
    # Elke ronde: dode kringen zoals gesloten verbindingen van hypercorn, dan een nieuwe catalogus (koud, of na een wijziging
    # van een product). De drempel van generatie 2 staat hoog, zodat geen volle ronde van zichzelf het afval opruimt voor de
    # bouw: zo ligt het er nog op het moment dat de catalogus opzij gaat, zoals in productie tussen twee volle rondes.
    thresholds: tuple[int, int, int] = gc.get_threshold()
    removed: int = _Server.removed
    frozen: list[int] = []
    gc.set_threshold(thresholds[0], thresholds[1], 1_000_000)
    try:
        for number in range(4):
            _dead_cycles_in_the_old_generation(PLANTED)
            if number == 2:
                await asyncio.to_thread(_execute, volume_dir / volume.DB_NAME, PRODUCT_CHANGE)
            else:
                await cold(volume_dir)()
            await _get(volume_client, "/api/prices/history?store=ah")
            frozen.append(gc.get_freeze_count())
    finally:
        gc.set_threshold(*thresholds)
    gc.collect()
    assert _Server.removed - removed == 4 * PLANTED  # niets van het afval is voor altijd bevroren
    assert len(set(frozen)) == 1, frozen  # er komt niets bij in de bevroren generatie


def _bought_outside_the_list(path: Path, count: int, reached: tuple[str, ...]) -> list[ah_price_index.Series]:
    """`count` producten van AH uit de prijsindex (dus gekocht) die het antwoord van /api/offers niet raken (niet in `reached`,
    `prices._answer_ids`: niet in de aanbiedingen, geen andere verpakking en geen naamgenoot), elk met een prijs voor vandaag. Zoals
    de ronde meestal schrijft: de naam, het merk, de verpakking en de prijs van de laatste week die al in `price_observations`
    staat, op een nieuwe dag. Een nieuwe prijswaarde kan een bonregel naar een ander product met dezelfde naam verschuiven, en
    dan bouwt de prijsgeschiedenis de catalogus terecht opnieuw op (`prices._catch_up`)."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        rows: list[tuple[Any, ...]] = conn.execute(
            "SELECT o.product_id, o.title, o.brand, o.unit_size, o.image, o.price FROM price_observations o "
            "WHERE o.store = 'ah' AND o.source = ? AND o.product_id NOT IN (SELECT value FROM json_each(?)) "
            "AND o.day = (SELECT MAX(day) FROM price_observations p WHERE p.store = 'ah' AND p.product_id = o.product_id) "
            "ORDER BY o.product_id LIMIT ?",
            (prices.PRICE_INDEX, json.dumps(list(reached)), count),
        ).fetchall()
    return [
        ah_price_index.Series(product_id, title, brand, unit_size, image, ((volume.TODAY, price),))
        for product_id, title, brand, unit_size, image, price in rows
    ]


@pytest.mark.volume
async def test_offers_stay_warm_during_a_price_index_round(volume_client: TestClientProtocol, volume_dir: Path) -> None:
    """De ronde langs de prijsindex bewaart een prijs per tien seconden. Een prijs van een product buiten de lijst laat de
    ETag van /api/offers staan, en een prijs van een bekend product bouwt de catalogus niet opnieuw op (`_build_catalogue`).
    Het antwoord met de bijgewerkte catalogus is daarna hetzelfde als een koud uitgerekend antwoord: de bijgewerkte catalogus mist niets."""
    path: str = "/api/offers?store=ah&week=2026-11-09"
    first: Any = await volume_client.get(path)  # de catalogus en de lijst opbouwen, buiten de meting
    assert first.status_code == 200
    etag: str = first.headers["ETag"]
    async with prices._connect() as conn:
        version: str = await prices._catalogue_version(conn, "ah")
        reached: tuple[str, ...] = await prices._answer_ids(conn, "ah", version, volume.TODAY)
    assert len(reached) > 2000, len(reached)  # de aanbiedingen van AH en wat erbij hoort
    series: list[ah_price_index.Series] = _bought_outside_the_list(volume_dir / volume.DB_NAME, 50, reached)
    assert len(series) == 50
    stamp: str = volume.NOW.isoformat(timespec="seconds")
    with mock.patch.object(prices, "_build_catalogue", wraps=prices._build_catalogue) as built:
        for found in series:
            await ah_price_index._mark(found.product_id, "ok", stamp, found)
            again: Any = await quiet(lambda: volume_client.get(path, headers={"If-None-Match": etag}))
            assert again.status_code == 304, found.product_id
        history: Any = await _get(volume_client, "/api/prices/history?store=ah&bought=1")
    assert history["products"]
    assert built.call_count == 0, "de prijzen en de prijsgeschiedenis werken de catalogus bij, zonder hem opnieuw op te bouwen"
    # Het antwoord in de cache is van voor de schrijfacties (de ETag bleef gelijk) en bewijst dus niets over de bijgewerkte catalogus.
    # Daarom eerst alleen die cache leegmaken: het antwoord wordt nu opnieuw beoordeeld met de catalogus die de ronde bijwerkte.
    volume_client.app.extensions["mealieshopper_offers_cache"].clear()
    warm_response: Any = await volume_client.get(path)
    assert warm_response.status_code == 200
    assert warm_response.headers["ETag"] == etag
    warm: Any = await warm_response.get_json()
    prices._CATALOGUES.clear()  # nu ook de catalogus: de volgende vraag bouwt hem koud op uit de database
    volume_client.app.extensions["mealieshopper_offers_cache"].clear()
    cold_response: Any = await volume_client.get(path)
    assert cold_response.status_code == 200
    assert cold_response.headers["ETag"] == etag
    assert await cold_response.get_json() == warm, "de bijgewerkte catalogus geeft hetzelfde antwoord als een koud opgebouwde"


# Wat `_window_shape` en `_answer_ids` per winkel aan de ETag van /api/offers geven (de vorm van het venster, en een SHA-256 van
# de ids), gemeten toen de lussen over de rijen nog op de loop liepen (f708d13). In de threadpool blijft de ETag dezelfde.
OFFERS_ETAG_PARTS: dict[str, tuple[str, str]] = {
    "ah": ("e6c4d0dfc4632735", "7efa9729564a6683"),
    "aldi": ("97d170e1550eee4a", "49aae36488a53a7f"),
    "crisp": ("97d170e1550eee4a", "4f53cda18c2baa0c"),
    "jumbo": ("cf293a2486804a12", "bb67a046524827f0"),
    "lidl": ("97d170e1550eee4a", "bf0ad8151e9afbd1"),
    "picnic": ("97d170e1550eee4a", "f40971b3fba882ef"),
}


@pytest.mark.volume
async def test_the_parts_of_the_offers_etag_are_unchanged(volume_dir: Path) -> None:
    found: dict[str, tuple[str, str]] = {}
    for store in offers.STORES:
        async with prices._connect() as conn:
            await prices._catalogue(conn, store, volume.TODAY)
            version: str = await prices._catalogue_version(conn, store)
            ids: tuple[str, ...] = await prices._answer_ids(conn, store, version, volume.TODAY)
            shape: str = await prices._window_shape(conn, store, volume.TODAY)
        found[store] = (shape, hashlib.sha256(json.dumps(ids).encode("utf-8")).hexdigest()[:16])
    assert found == OFFERS_ETAG_PARTS


# Wat alle catalogi en de memo's van hun namen aan een volle ronde van de GC toevoegen: het verschil voor en na het laden, want in
# de hele suite leeft de rest van de tests mee (een volle ronde loopt dan ook langs hun 340.000 objecten). Gemeten na taak 9c:
# 1.300 gevolgde objecten en 2,4 ms erbij (3.12), 17.000 en 8 ms (3.15, die ook de dicts van de bonregels volgt). Ervoor voegden
# de catalogi 525.000 objecten en 125 ms per ronde toe, zes tot acht keer per koude bouw van AH (gc_watch.py).
ADDED_TRACKED_LIMIT: int = 60_000
ADDED_COLLECTION_SECONDS: float = 0.05
NAME_MEMOS: tuple[Any, ...] = (
    name_keys.fold,
    name_keys.near,
    offer_categories.categorize,
    offer_categories.offer_category,
    line_offers._parts,
    line_offers._stem,
    line_offers._significant,
    prices._size_of,
)


def _full_collection() -> tuple[float, float, int]:
    """De beste van drie volle rondes van de GC (een hik van de machine telt niet): de rekentijd en de wandtijd, en hoeveel
    objecten de GC daarna volgt.

    De test toetst de rekentijd van deze thread (`time.thread_time`): dat is de ronde zelf. De wandtijd telt ook mee hoe lang de
    thread op de GIL wacht en hoe lang de machine een ander proces laat draaien. In de volledige suite op 3.15 kwam er zo 68 ms
    wandtijd bij, terwijl de ronde in de volumetests met de catalogi 12 ms rekentijd erbij krijgt, met de wandtijd gelijk aan de
    rekentijd, ook met de gc-callbacks van de suite eruit of met 1,2 miljoen objecten extra (2026-11-14). De wandtijd staat in
    de melding, zodat te zien is of een verschil van buiten de ronde komt.
    """
    seconds: list[float] = []
    walls: list[float] = []
    for _ in range(3):
        started: float = time.thread_time()
        started_wall: float = time.perf_counter()
        gc.collect()
        walls.append(time.perf_counter() - started_wall)
        seconds.append(time.thread_time() - started)
    return min(seconds), min(walls), len(gc.get_objects())


@pytest.mark.volume
async def test_the_catalogues_keep_a_full_collection_short(volume_client: TestClientProtocol) -> None:
    for memo in NAME_MEMOS:
        memo.cache_clear()
    # In een thread: een volle ronde op de loop telde bij de bewaker als stilstand van de app (de callback van gc_watch is de
    # eerste regel van de app na de ronde), met de hele suite erbij 270 ms op 3.15. De ronde zelf is hier wat de test meet.
    before_seconds, before_wall, before_tracked = await asyncio.to_thread(_full_collection)
    await prices.warm_catalogues(today=volume.TODAY)
    for store in ("ah", "jumbo"):
        await _get(volume_client, f"/api/offers?store={store}&week=2026-11-09")
        await _get(volume_client, f"/api/prices/history?store={store}")
    assert len(prices._CATALOGUES) == len(offers.STORES)
    after_seconds, after_wall, after_tracked = await asyncio.to_thread(_full_collection)
    assert after_tracked - before_tracked < ADDED_TRACKED_LIMIT, (before_tracked, after_tracked)
    assert after_seconds - before_seconds < ADDED_COLLECTION_SECONDS, {
        "rekentijd": (before_seconds, after_seconds),
        "wandtijd": (before_wall, after_wall),
    }


# Hoeveel gevolgde objecten een koude bouw van AH er hooguit bij heeft op het moment dat een volle ronde van de GC begint: dan
# loopt de ronde langs alles, met de GIL vast. Na taak 9c is de vaste stand met alle catalogi zo'n 120.000 (de app en de tests
# erbij), dus dit houdt de piek ruim binnen twee keer de vaste stand. Gemeten (3.12): voor de review van taak 9c 363.590 erbij (de
# rijen als sqlite3.Row, een dict en twee sets per product, een lijst per product in `_link_receipt_rows`), daarna 50.283. Wat
# overblijft zijn vooral de regels van de bon als sqlite3.Row (17.000) en de tuples van de producten tot een ronde ze loslaat.
BUILD_PEAK_ADDED_LIMIT: int = 80_000


@pytest.mark.volume
async def test_a_cold_build_keeps_the_tracked_set_small(volume_dir: Path) -> None:
    peaks: list[int] = []

    def at_full_collection(phase: str, info: dict[str, Any]) -> None:
        if phase == "start" and info.get("generation") == 2:
            peaks.append(len(gc.get_objects()))

    # De heap van de rest van de suite gaat in de vaste generatie: een volle ronde komt pas als er sinds de vorige een kwart van
    # wat de oude generatie telt bij kwam, en met de hele suite erin kwam die tijdens de bouw niet (de test mat dan niets). De
    # tweede `collect` zet die telling op wat na `freeze` over is: bijna niets. `get_objects` telt de vaste generatie niet.
    gc.collect()
    gc.freeze()
    try:
        gc.collect()
        before: int = len(gc.get_objects())
        gc.callbacks.append(at_full_collection)
        try:
            await prices.warm_catalogues(["ah"], today=volume.TODAY)
        finally:
            gc.callbacks.remove(at_full_collection)
    finally:
        gc.unfreeze()
    assert "ah" in {key[1] for key in prices._CATALOGUES}, "de catalogus van AH is gebouwd"
    assert peaks, "geen volle ronde van de GC tijdens de bouw: dan meet deze test niets"
    assert max(peaks) - before < BUILD_PEAK_ADDED_LIMIT, (before, peaks)


# --- doeltijden -------------------------------------------------------------------------------------------------------
#
# Het ontwerp van taak 9 zet doeltijden voor /api/offers?store=ah, als `total` van Server-Timing (MEALIESHOPPER_TELEMETRY): opnieuw
# oordelen met de catalogus in het geheugen onder 1 s, koud onder 1,5 s. De grenzen hieronder hebben marge voor een tragere
# CI-machine, zodat een test pas faalt bij een echte terugval. Gemeten na taak 9d op de volumedatabase (beste van drie, Python 3.12,
# met andere agents op de machine): opnieuw oordelen 957 ms, koud 2.618 ms. Het grootste deel van koud is de bouw van de
# catalogus, die taak 9c kleiner maakt. In de eindreview op een M5 Max 883 en 2.006 ms: een runner van GitHub is zo'n twee keer
# trager, dus met `CI` gezet melden de tests alleen de tijd (`_judge_speed`).
OFFERS_AH: str = "/api/offers?store=ah&week=2026-11-09"
REJUDGE_LIMIT_MS: float = 1500.0
COLD_LIMIT_MS: float = 2500.0
_TOTAL: re.Pattern[str] = re.compile(r"\btotal;dur=([0-9.]+)")


def server_total(response: Response) -> float:
    """De `total` van de header Server-Timing, in milliseconden."""
    found: re.Match[str] | None = _TOTAL.search(response.headers.get("Server-Timing", ""))
    assert found is not None, response.headers.get("Server-Timing")
    return float(found.group(1))


async def best_total(volume_dir: Path, monkeypatch: pytest.MonkeyPatch, prepare: Callable[[], Awaitable[None]], attempts: int = 3) -> float:
    """De beste `total` van `attempts` aanvragen van `OFFERS_AH`, elk na `prepare`, op een app met de telemetrie aan. De eerste
    aanvraag bouwt de catalogus en vult de caches van de namen (buiten de meting), zoals een app die al even draait."""
    monkeypatch.setenv("MEALIESHOPPER_TELEMETRY", "true")
    app: Quart = create_app()
    totals: list[float] = []
    async with app.test_app() as test_app:
        client: TestClientProtocol = test_app.test_client()
        assert (await client.get(OFFERS_AH)).status_code == 200
        for _ in range(attempts):
            await prepare()
            response: Response = await client.get(OFFERS_AH)
            assert response.status_code == 200
            totals.append(server_total(response))
    return min(totals)


def _judge_speed(name: str, best: float, limit: float, capsys: pytest.CaptureFixture[str]) -> None:
    """Meldt de gemeten tijd altijd, langs de opvang van pytest heen, zodat ook het log van CI hem toont. Met de omgevingsvariabele
    `CI` (GitHub zet die) slaat de test de grens over: die geldt voor een snelle machine, een runner is zo'n twee keer trager."""
    with capsys.disabled():
        print(f"\n{name}: {best:.0f} ms (grens {limit:.0f} ms)")
    if os.environ.get("CI"):
        pytest.skip(f"{name} duurde {best:.0f} ms: op CI geen grens van {limit:.0f} ms")
    assert best < limit, f"{name} duurde {best:.0f} ms (grens {limit:.0f} ms)"


@pytest.mark.volume
async def test_judging_with_a_built_catalogue_is_fast_enough(
    volume_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    best: float = await best_total(volume_dir, monkeypatch, built(volume_dir, "ah"))
    _judge_speed("opnieuw oordelen", best, REJUDGE_LIMIT_MS, capsys)


@pytest.mark.volume
async def test_cold_offers_are_fast_enough(volume_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    best: float = await best_total(volume_dir, monkeypatch, cold(volume_dir))
    _judge_speed("koud", best, COLD_LIMIT_MS, capsys)


# --- de andere zware paden (taak 10) ----------------------------------------------------------------------------------
#
# Elk pad dat met de rijen van productie rekent: de status van de aanbiedingen, het vergelijken van verpakkingen, de pagina's van
# de aankopen, een synchronisatie, de rondes op de achtergrond (prijsindex, losse namen, koppelen, de AI) en de nachtelijke run. Een
# winkel is nagebootst: een zoekopdracht geeft een vaste lijst, een pagina van de prijsindex is de opgenomen pagina, en wachten
# tussen twee verzoeken duurt niets. Elke poging van `quiet` controleert zelf dat het werk gebeurde: een ronde die na de eerste
# poging niets meer te doen heeft, meet niets. Waar een ronde haar werk afvinkt, zet `restored` de tabellen voor elke poging terug.

PRICE_INDEX_PAGE: Path = Path(__file__).parent / "fixtures" / "ahprijsindex-product-446406.html"
PRICE_INDEX_PRODUCTS: int = 25  # producten per ronde van de prijsindex, elk met 225 weekprijzen
STAMP: str = volume.NOW.isoformat(timespec="seconds")


async def _no_wait(seconds: float) -> None:
    """Wachten tussen twee verzoeken aan een winkel: in een volumetest meteen klaar."""
    del seconds


async def _always_linked(store: str) -> bool:
    """`offers.linked` voor een nagebootste winkel: elke winkel is gekoppeld."""
    del store
    return True


def _scalar(path: Path, sql: str) -> Any:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchone()[0]


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _restore(path: Path, saved: dict[str, tuple[list[str], list[tuple[Any, ...]]]]) -> None:
    """Zet de tabellen van `saved` terug: alle rijen weg, de bewaarde rijen erin. Een kolom die er later bij kwam, wordt leeg."""
    with contextlib.closing(sqlite3.connect(path, timeout=30)) as conn:
        present: set[str] = _table_names(conn)
        for table, (columns, rows) in saved.items():
            if table not in present:
                continue
            conn.execute(f"DELETE FROM {table}")
            if rows:
                marks: str = ", ".join("?" * len(columns))
                conn.executemany(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})", rows)
        conn.commit()


def restored(path: Path, tables: tuple[str, ...]) -> Callable[[], Awaitable[None]]:
    """Een `prepare` voor `quiet`: elke poging begint met deze tabellen zoals ze nu zijn (een tabel die er nu niet is, begint
    leeg). Zo heeft een ronde die haar werk afvinkt in elke poging hetzelfde werk. Het terugzetten gaat in een thread."""
    saved: dict[str, tuple[list[str], list[tuple[Any, ...]]]] = {}
    with contextlib.closing(sqlite3.connect(path)) as conn:
        present: set[str] = _table_names(conn)
        for table in tables:
            if table in present:
                cursor: sqlite3.Cursor = conn.execute(f"SELECT * FROM {table}")
                saved[table] = ([column[0] for column in cursor.description], cursor.fetchall())
            else:
                saved[table] = ([], [])

    async def prepare() -> None:
        await asyncio.to_thread(_restore, path, saved)

    return prepare


def _store_offers(path: Path, store: str) -> list[dict[str, Any]]:
    """De aanbiedingen van `store` uit de volumedatabase in de vorm van `offers.FETCHERS`: wat een nagebootste winkel teruggeeft."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        rows: list[sqlite3.Row] = conn.execute("SELECT * FROM offers WHERE store = ? ORDER BY position", (store,)).fetchall()
    return [
        {"id": row["product_id"], "title": row["title"], "brand": row["brand"], "unitSize": row["unit_size"], "price": row["price"],
         "priceBefore": row["price_before"], "promoLabel": row["promo_label"], "image": row["image"], "url": row["url"],
         "validFrom": row["valid_from"], "validUntil": row["valid_until"], "categoryHint": row["category_hint"]}
        for row in rows
    ]  # fmt: skip


def _fetcher(found: list[dict[str, Any]]) -> Callable[[], Awaitable[list[dict[str, Any]]]]:
    """Een fetcher van `offers.FETCHERS` die `found` geeft, elke keer een nieuwe kopie (`offers.sync` past de dicts niet aan)."""

    async def fetch() -> list[dict[str, Any]]:
        return [dict(offer) for offer in found]

    return fetch


def _shifted(found: list[dict[str, Any]], step: int) -> list[dict[str, Any]]:
    """`found` met een andere prijs voor een op de tien aanbiedingen: een synchronisatie sluit dan rijen in `offer_history` en
    begint nieuwe, zoals elke week."""
    return [
        {**offer, "price": round(float(offer["price"] or 1) + 0.01 * step, 2)} if number % 10 == step % 10 else offer
        for number, offer in enumerate(found)
    ]


PACK_UNITS: tuple[str, ...] = ("g", "ml", "stuks")  # elke soort eenheid, zodat er naast elk product verpakkingen staan


async def _pack_search(query: Any, limit: int = 5) -> list[dict[str, Any]]:
    """Een zoekopdracht bij een nagebootste winkel: `limit` verpakkingen van het gezochte product in elke soort eenheid, in de
    vorm van `search_products`."""
    return [
        {"id": f"{9_000_000 + number}", "title": f"{query} {100 * (number + 1)} {PACK_UNITS[number % 3]}", "brand": "AH",
         "unitSize": f"{100 * (number + 1)} {PACK_UNITS[number % 3]}", "price": round(0.49 + 0.37 * number, 2), "image": "",
         "url": ""}
        for number in range(limit)
    ]  # fmt: skip


def _hq_search(path: Path) -> Callable[[str], Awaitable[list[tuple[int, int, str, str]]]]:
    """`ah.search_hq_ids` van een nagebootste AH: een zoekopdracht vindt de artikelnummers van de bonregels met die naam (de helft
    van de namen, vast per naam), zoals AH ze teruggeeft: (hqId, webshopId, titel, foto)."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        rows: list[tuple[Any, ...]] = conn.execute("SELECT DISTINCT name, product_id FROM ah_receipt_items WHERE product_id IS NOT NULL").fetchall()
    by_name: dict[str, list[int]] = {}
    for name, product_id in rows:
        by_name.setdefault(" ".join(str(name).split()).casefold(), []).append(int(product_id))

    async def search(query: str) -> list[tuple[int, int, str, str]]:
        if zlib.crc32(query.encode("utf-8")) % 2:  # vast per naam, anders dan `hash` (PYTHONHASHSEED)
            return []
        ids: list[int] = by_name.get(" ".join(query.split()).casefold(), [])
        return [(hq_id, 7_000_000 + hq_id, query.title(), f"https://static.ah.nl/dam/product/{hq_id}") for hq_id in ids]

    return search


async def _ah_products(product_ids: list[int]) -> list[dict[str, Any]]:
    """`ah.get_products_by_ids` van een nagebootste AH: elk product met een foto, een merk en een inhoud."""
    return [
        {"id": product_id, "title": f"AH Product {product_id}", "brand": "AH", "unitSize": "1 stuk",
         "image": f"https://static.ah.nl/dam/product/{product_id}"}
        for product_id in product_ids
    ]  # fmt: skip


async def _no_image(*args: Any) -> tuple[bytes, str]:
    """`_download` van de afbeeldingencache en van `product_images` zonder winkel: geen bruikbare afbeelding, zoals een winkel
    die iets anders terugstuurt."""
    del args
    raise ValueError("geen afbeelding in een volumetest")


@pytest.fixture
def fake_stores(volume_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nagebootste winkels: AH voor het koppelen en de foto's van de bonnen, zonder wachten en zonder uurbudget (de tests draaien
    de rondes vaker na elkaar dan een uur toestaat), en geen enkele foto (de afbeeldingencache en `product_images`)."""
    monkeypatch.setattr(ah, "search_hq_ids", _hq_search(volume_dir / volume.DB_NAME))
    monkeypatch.setattr(ah, "get_products_by_ids", _ah_products)
    monkeypatch.setattr(ah_orders, "_wait", _no_wait)
    monkeypatch.setattr(ah_orders, "RECEIPT_PRODUCTS_PER_HOUR", 1_000_000)
    # Het tempo van AH geldt voor het hele proces: de verzoeken van deze test tellen na de test niet mee voor het uurbudget.
    monkeypatch.setitem(ah_orders._PACE, "recent", collections.deque())
    monkeypatch.setitem(ah_orders._PACE, "last", float("-inf"))
    monkeypatch.setattr(image_cache, "_wait", _no_wait)
    monkeypatch.setattr(image_cache, "_download", _no_image)
    monkeypatch.setattr(product_images, "_download", _no_image)


async def _finished(*names: str) -> None:
    """Wacht op de achtergrondtasks met deze namen (`tasks.running`), als ze lopen: hun werk hoort bij de meting."""
    for name, task in tasks.running().items():
        base, _, number = name.rpartition("-")
        if name in names or (base in names and number.isdigit()):  # `tasks.spawn` geeft een tweede task "-2" erachter
            await task


@pytest.mark.volume
async def test_offer_status_and_overview_do_not_stall(volume_client: TestClientProtocol) -> None:
    async def status() -> Any:
        answer: Any = await _get(volume_client, "/api/offers/status")
        assert answer["stores"]["ah"]["total"] == volume.SIZES["offers_ah"], answer["stores"]
        return answer

    await quiet(status)


@pytest.mark.volume
async def test_price_compare_does_not_stall(volume_client: TestClientProtocol, volume_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Een gekocht product buiten de aanbiedingen: `prices._known_product` leest dan de lijst en de bewaarde prijzen.
    product_id: str = _scalar(
        volume_dir / volume.DB_NAME,
        "SELECT CAST(i.product_id AS TEXT) FROM ah_order_items i JOIN price_observations o ON o.store = 'ah' "
        "AND o.product_id = CAST(i.product_id AS TEXT) AND o.source != 'public_unknown' WHERE CAST(i.product_id AS TEXT) NOT IN "
        "(SELECT product_id FROM offers WHERE store = 'ah') ORDER BY i.product_id LIMIT 1",
    )
    monkeypatch.setattr(prices, "_search_function", lambda store: _pack_search)

    async def compare() -> Any:
        answer: Any = await _get(volume_client, f"/api/prices/compare?store=ah&id={product_id}")
        assert len(answer["candidates"]) > 1 and not answer["product"]["onOffer"], answer
        return answer

    await quiet(compare)


# De ingelezen bestellingen van AH (bevestigingsmails, `price_import.py`): de lijst en een bestelling.
IMPORTED_PAGES: tuple[str, ...] = ("/api/imported-orders/ah", "/api/imported-orders/ah/mail-00000")
PURCHASE_PAGES: tuple[str, ...] = (
    "/api/ah/orders",
    "/api/ah/orders/900000",
    "/api/ah/receipts",
    "/api/ah/receipts/bon-00000",
    "POST /api/ah/receipts/bon-00000/products",
    "/api/ah/receipts/search?q=AH",
    "/api/ah/receipts/search?q=melk&limit=all",
    "/api/ah/purchases/search?q=ah&limit=all",
    "/api/ah/purchases/search?q=melk&limit=all",
    "/api/jumbo/orders",
    "/api/jumbo/purchases/search?q=jumbo&limit=all",
    "/api/picnic/orders",
    "/api/crisp/orders",
    *IMPORTED_PAGES,
)


def _has_rows(answer: Any) -> bool:
    """Of een antwoord van een pagina van de aankopen iets bevat: een lijst met regels, of een bon of bestelling met regels."""
    if isinstance(answer, list):
        return bool(answer)
    return isinstance(answer, dict) and any(isinstance(value, list) and value for value in answer.values())


@pytest.mark.volume
@pytest.mark.parametrize("path", PURCHASE_PAGES)
async def test_purchase_and_receipt_pages_do_not_stall(volume_client: TestClientProtocol, fake_stores: None, path: str) -> None:
    method, _, address = path.rpartition(" ")

    async def page() -> Any:
        response: Response = await volume_client.open(address, method=method or "GET")
        assert response.status_code == 200, (path, response.status_code)
        await _finished("receipt-images")  # de bonnenlijst vult de foto's aan op de achtergrond
        answer: Any = await response.get_json()
        assert _has_rows(answer), (path, str(answer)[:300])
        return answer

    await quiet(page)


async def _cold_names() -> None:
    """Leegt de memo's van de namen (`NAME_MEMOS`): de eerste aanvraag na het starten vouwt elke naam opnieuw."""
    for memo in NAME_MEMOS:
        memo.cache_clear()


@pytest.mark.volume
@pytest.mark.parametrize("path", IMPORTED_PAGES)
async def test_imported_orders_do_not_stall_with_cold_name_memos(volume_client: TestClientProtocol, path: str) -> None:
    # Het koppelen op naam (`prices.link_names`) vouwt de namen van de winkel: met lege memo's 316 tot 328 ms op de loop.
    async def page() -> Any:
        answer: Any = await _get(volume_client, path)
        assert _has_rows(answer), (path, str(answer)[:300])
        return answer

    await quiet(page, prepare=_cold_names)


@pytest.mark.volume
async def test_an_offers_sync_does_not_stall(volume_dir: Path, fake_stores: None, monkeypatch: pytest.MonkeyPatch) -> None:
    found: list[dict[str, Any]] = _store_offers(volume_dir / volume.DB_NAME, "ah")
    assert len(found) == volume.SIZES["offers_ah"]
    step: list[int] = [0]
    app: Quart = create_app()

    async def sync_and_list() -> Any:
        step[0] += 1
        with mock.patch.dict(offers.FETCHERS, {"ah": _fetcher(_shifted(found, step[0]))}):
            synced: dict[str, Any] = await offers.sync("ah")
        answer: Any = await _get(client, "/api/offers?store=ah&week=2026-11-09")
        assert synced["total"] > 2000 and answer["syncedAt"] == synced["syncedAt"] and answer["offers"], step  # deze week
        return answer

    with frozen_like_production(monkeypatch):
        async with app.test_app() as test_app:
            client: TestClientProtocol = test_app.test_client()
            await quiet(sync_and_list)


def _price_index_page(request: httpx.Request) -> httpx.Response:
    """De opgenomen pagina van ahprijsindex.nl, voor het product van het verzoek: 225 weekprijzen."""
    product_id: str = str(request.url.path).rsplit("/", 1)[-1]
    text: str = PRICE_INDEX_PAGE.read_text(encoding="utf-8").replace("446406", product_id)
    return httpx.Response(200, text=text, headers={"Content-Type": "text/html; charset=utf-8"})


@pytest.mark.volume
async def test_a_price_index_round_does_not_stall(volume_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Elke poging vraagt de volgende producten: wat al gevraagd is, wacht twee weken.
    monkeypatch.setenv("MEALIESHOPPER_PRICE_INDEX", "true")
    monkeypatch.setattr(ah_price_index, "_sleep", _no_wait)

    async def price_index_round() -> Any:
        result: Any = await ah_price_index.run_round(limit=PRICE_INDEX_PRODUCTS, now=STAMP)
        assert result["checked"] == PRICE_INDEX_PRODUCTS and result["prices"] >= 100 * PRICE_INDEX_PRODUCTS, result
        return result

    with helpers.served(side_effect=_price_index_page):
        await quiet(price_index_round)


async def _loose_search(name: Any, limit: int = 5) -> list[dict[str, Any]]:
    """Een zoekopdracht van de ronde voor losse namen bij een nagebootste winkel: een paar producten met de naam erin."""
    return [
        {"id": f"{8_000_000 + number}", "title": f"{name} {('', 'mini', 'groot', 'bio')[number % 4]}".strip(), "brand": "AH",
         "unitSize": f"{250 * (number + 1)} g", "price": round(1.29 + 0.5 * number, 2), "image": "", "url": ""}
        for number in range(min(limit, 6))
    ]  # fmt: skip


LOOSE_NAME_TABLES: tuple[str, ...] = ("loose_names", "product_links")


@pytest.mark.volume
async def test_the_loose_names_round_does_not_stall(volume_dir: Path, fake_stores: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loose_names, "_default_search", lambda store: _loose_search)
    monkeypatch.setattr(loose_names, "_wait", _no_wait)

    async def loose_round() -> Any:
        result: Any = await loose_names.run_all_stores("nightly", now=STAMP, only="ah")
        assert result["stores"]["ah"]["searches"] == loose_names.SEARCHES_PER_ROUND, result
        return result

    await quiet(loose_round, prepare=restored(volume_dir / volume.DB_NAME, LOOSE_NAME_TABLES))


def _without_last_linking_round(path: Path) -> Callable[[], Awaitable[None]]:
    """De `prepare` van het koppelen: `ah_receipt_products` zoals bij het begin, en geen laatste ronde. `SETTING_LAST_ROUND` telt
    de rondes met hetzelfde tijdstip bij elkaar op, en de klok staat in een volumetest stil."""
    tables: Callable[[], Awaitable[None]] = restored(path, ("ah_receipt_products",))

    async def prepare() -> None:
        await tables()
        await auth.set_setting(ah_orders.SETTING_LAST_ROUND, "")

    return prepare


@pytest.mark.volume
async def test_linking_receipt_lines_does_not_stall(volume_dir: Path, fake_stores: None) -> None:
    async def linking_round() -> Any:
        await ah_orders.run_linking(None)
        await _finished("linking-run")
        status: Any = await ah_orders.linking_status()
        last: Any = status["lastRound"] or {}
        # De foto's: de bonregels van de volumedatabase hebben al een merk en een inhoud, dus daar is niets te doen.
        assert last.get("searches", 0) > 0 and last.get("found", 0) > 0, status
        return status

    await quiet(linking_round, prepare=_without_last_linking_round(volume_dir / volume.DB_NAME))


MCP_TOOLS: tuple[Any, ...] = (
    pytest.param("get_price_history", {"store": "ah", "limit": 50}, "products", id="get_price_history"),
    pytest.param("get_price_history", {"store": "ah", "bought": True, "limit": 50}, "products", id="get_price_history-bought"),
    pytest.param("get_price_history", {"query": "melk", "limit": 50}, "products", id="get_price_history-melk"),
    pytest.param("review_offer_matches", {"store": "ah", "limit": 100}, "", id="review_offer_matches"),
    pytest.param("list_offer_mismatches", {}, "", id="list_offer_mismatches"),
    pytest.param("list_ah_orders", {"limit": 200}, "orders", id="list_ah_orders"),
    pytest.param("list_ah_receipts", {"limit": 200}, "receipts", id="list_ah_receipts"),
    pytest.param("get_ah_receipt", {"receipt_id": "bon-00000"}, "items", id="get_ah_receipt"),
    pytest.param("search_ah_purchases", {"query": "melk", "limit": 200}, "occurrences", id="search_ah_purchases"),
)


@pytest.mark.volume
@pytest.mark.parametrize(("tool", "arguments", "listed"), MCP_TOOLS)
async def test_mcp_tools_do_not_stall(volume_client: TestClientProtocol, tool: str, arguments: dict[str, Any], listed: str) -> None:
    # `listed`: de lijst die in het antwoord niet leeg mag zijn. Zonder recepten en meldingen heeft de volumedatabase voor
    # review_offer_matches en list_offer_mismatches geen paren: die lezen wel de aanbiedingen.
    async def call() -> Any:
        answer: Any = await mcp.call_tool(tool, arguments)
        assert not answer["isError"], answer
        text: str = answer["content"][0]["text"]  # ingekort boven mcp.MAX_RESULT_CHARS, dus geen JSON meer
        if listed:
            assert f'"{listed}": [' in text and f'"{listed}": []' not in text, (tool, text[:300])
        return answer

    await quiet(call)


# Wat de nachtelijke run afvinkt: de gewone prijs per aankoopregel, het koppelen en de foto's van de bonnen, de losse namen en de
# afbeeldingencache. Elke poging begint daar weer mee zoals de database het had.
NIGHTLY_TABLES: tuple[str, ...] = (
    "ah_order_items", "jumbo_order_items", "ah_receipt_items", "ah_receipt_products", "loose_names", "product_links", "image_cache",
)  # fmt: skip


async def _ah_only() -> list[str]:
    """`loose_names._linked_stores` met AH gekoppeld."""
    return ["ah"]


def _nightly(volume_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], Awaitable[Any]]:
    """Een nachtelijke run (`offers_schedule.run_all`) met nagebootste winkels, met daarna de tasks die hij start. Elke run heeft
    andere prijzen bij een op de tien aanbiedingen, en controleert dat elk onderdeel werk had. Binnen `app.test_app()`
    aanroepen."""
    path: Path = volume_dir / volume.DB_NAME
    stores: dict[str, list[dict[str, Any]]] = {store: _store_offers(path, store) for store in offers.STORES}
    monkeypatch.setattr(offers, "linked", _always_linked)
    monkeypatch.setattr(loose_names, "_linked_stores", _ah_only)
    monkeypatch.setattr(loose_names, "_default_search", lambda store: _loose_search)
    monkeypatch.setattr(loose_names, "_wait", _no_wait)
    step: list[int] = [0]

    async def nightly() -> Any:
        step[0] += 1
        fetchers: dict[str, Any] = {store: _fetcher(_shifted(found, step[0])) for store, found in stores.items()}
        with mock.patch.dict(offers.FETCHERS, fetchers):
            result: Any = await offers_schedule.run_all("scheduled", volume.NOW)
        await _finished(loose_names.TASK_NAME, "warm-offers", "image-prefetch")
        loose: Any = await loose_names.last_round()
        assert result["stores"]["ah"]["count"] > 2000, result["stores"]  # deze week, zonder die van volgende week
        assert result.get("regularPrices", {}).get("lines", 0) > 0, result
        assert result.get("receiptProducts", {}).get("searches", 0) > 0, result
        assert loose["stores"]["ah"]["searches"] > 0, loose
        return result

    return nightly


@pytest.mark.volume
async def test_the_nightly_tasks_do_not_stall(volume_dir: Path, fake_stores: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # De ronde langs de prijsindex staat in de tests uit (conftest.py): die heeft haar eigen test hierboven.
    nightly: Callable[[], Awaitable[Any]] = _nightly(volume_dir, monkeypatch)
    app: Quart = create_app()  # met de opwarmer van /api/offers, die de run als laatste aanroept
    with frozen_like_production(monkeypatch):
        async with app.test_app():
            await quiet(nightly, prepare=restored(volume_dir / volume.DB_NAME, NIGHTLY_TABLES))


# Hoeveel gevolgde objecten een nachtelijke run er hooguit bij heeft op het moment dat een volle ronde van de GC begint, in welke
# thread ook: zoals `BUILD_PEAK_ADDED_LIMIT` voor een koude bouw. Daar horen de catalogi van alle winkels bij, die de run bouwt.
NIGHTLY_PEAK_ADDED_LIMIT: int = 90_000


# Hoeveel gevolgde objecten het opwarmen van /api/offers voor AH er hooguit bij heeft na een stap in de rekenthread. Tot
# 20-11-2026 hield het oordeel de lijnacties als dicts (ruim 20.000) en alle bewaarde prijzen van twee weken als rijen (14.700)
# vast: na een stap bijna 89.400 objecten, op het drukste moment binnen een stap 90.000 tot 110.000, waardoor
# `test_a_nightly_run_keeps_the_tracked_set_small` faalde zodra een volle ronde van de GC in het opwarmen viel. Daarna na een stap
# hooguit 64.800, met en zonder gedeelde prijzen.
WARM_PEAK_ADDED_LIMIT: int = 80_000


@pytest.mark.volume
@pytest.mark.parametrize("shared", [False, True], ids=["eigen-prijzen", "gedeelde-prijzen"])
async def test_the_offers_warm_keeps_the_tracked_set_small(volume_dir: Path, monkeypatch: pytest.MonkeyPatch, shared: bool) -> None:
    # Gemeten na elke `compute.run`, niet bij het begin van een ronde van de GC: zo hangt de uitkomst niet af van wanneer de GC
    # toevallig loopt. Na `_judge` leven de feiten en het antwoord tegelijk, het drukste moment van het opwarmen.
    monkeypatch.setenv("MEALIESHOPPER_SHARED_PRICES", "true" if shared else "false")
    app: Quart = create_app()
    async with app.test_app():
        await prices.warm_catalogues(["ah"])
        warm: Callable[..., Awaitable[None]] = app.extensions["mealieshopper_warm_offers"]
        await warm(("ah",))
        async with auth.connect() as conn:  # een eigen koppeling: een nieuwe ETag, dus het volgende opwarmen rekent opnieuw
            await conn.execute(
                "INSERT INTO product_links (store, kind, key, product_id, title, brand, unit_size, image, source_name, created_at, origin)"
                " VALUES ('ah', 'name', 'opwarmtest', '999999999', 'proef', '', '', '', 'proef', '2026-11-17T19:00:00+00:00', 'exact')"
            )
            await conn.commit()
        added: list[int] = []
        original: Callable[..., Awaitable[Any]] = compute.run

        async def counted(function: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
            try:
                return await original(function, *args, **kwargs)
            finally:
                added.append(len(gc.get_objects()) - before)

        gc.collect()
        gc.freeze()
        try:
            before: int = len(gc.get_objects())
            monkeypatch.setattr(compute, "run", counted)
            await warm(("ah",))
        finally:
            monkeypatch.setattr(compute, "run", original)
            gc.unfreeze()
    assert len(added) > 10, "het opwarmen rekende niet opnieuw: dan meet deze test niets"
    assert max(added) < WARM_PEAK_ADDED_LIMIT, sorted(added)[-3:]


@pytest.mark.volume
async def test_a_nightly_run_keeps_the_tracked_set_small(volume_dir: Path, fake_stores: None, monkeypatch: pytest.MonkeyPatch) -> None:
    peaks: list[int] = []

    def at_full_collection(phase: str, info: dict[str, Any]) -> None:
        if phase == "start" and info.get("generation") == 2:
            peaks.append(len(gc.get_objects()))

    nightly: Callable[[], Awaitable[Any]] = _nightly(volume_dir, monkeypatch)
    app: Quart = create_app()
    async with app.test_app():
        # Zoals in `test_a_cold_build_keeps_the_tracked_set_small`: de rest van de suite in de vaste generatie.
        gc.collect()
        gc.freeze()
        try:
            gc.collect()
            before: int = len(gc.get_objects())
            gc.callbacks.append(at_full_collection)
            try:
                await nightly()
            finally:
                gc.callbacks.remove(at_full_collection)
        finally:
            gc.unfreeze()
    assert peaks, "geen volle ronde van de GC tijdens de run: dan meet deze test niets"
    assert max(peaks) - before < NIGHTLY_PEAK_ADDED_LIMIT, (before, sorted(peaks)[-5:])


FILE_CHUNK: int = 1024 * 1024


async def _file_chunks(path: Path) -> AsyncIterator[bytes]:
    """Een bestand in stukken van een MB, zoals `request.body` een upload aanlevert. Het lezen gaat in een thread."""
    with path.open("rb") as handle:
        while chunk := await asyncio.to_thread(handle.read, FILE_CHUNK):
            yield chunk


@pytest.mark.volume
async def test_a_backup_and_its_restore_do_not_stall(volume_client: TestClientProtocol, volume_dir: Path) -> None:
    # Wat de knoppen onder Instellingen > Back-up doen: het bestand maken (in een thread, zoals de route), het klaarzetten en
    # controleren, en het terugzetten als achtergrondtask (`backup-restore-<id>`). Elke poging doet het hele werk opnieuw.
    made: Path = volume_dir / "volume-backup.json"
    await backup.ensure_schemas()

    async def backup_and_restore() -> Any:
        await asyncio.to_thread(backup.write_backup, made, links=False, box=None)
        staged: dict[str, Any] = await backup.stage(_file_chunks(made), None)
        job: dict[str, Any] = await backup.start_job(staged["token"], "")
        await _finished(f"backup-restore-{job['id']}")
        done: Any = await backup.latest_job()
        assert done["status"] == "done" and staged["counts"] and done["id"] == job["id"], (done, staged["counts"])
        return done

    try:
        await quiet(backup_and_restore)
    finally:
        made.unlink(missing_ok=True)


@pytest.mark.volume
async def test_a_price_archive_import_does_not_stall(volume_client: TestClientProtocol, volume_dir: Path) -> None:
    # Een export van het prijsarchief (in een thread, zoals de route) en die weer inlezen: het klaarzetten en controleren, en
    # het invoegen als achtergrondtask (`price-archive-<id>`). Alles staat er al, dus het inlezen vergelijkt elke regel.
    made: Path = volume_dir / "volume-archive.zip"
    await price_archive.ensure_schema()

    async def export_and_import() -> Any:
        header: dict[str, Any] = await asyncio.to_thread(price_archive_export.write_export, made)
        staged: dict[str, Any] = await price_archive.stage(_file_chunks(made), None)
        job: dict[str, Any] = await price_archive.start_job(staged["token"])
        await _finished(f"price-archive-{job['id']}")
        done: Any = await price_archive.latest_job()
        assert sum(header["counts"]["offers"].values()) > 100_000, header["counts"]
        assert done["status"] == "done" and done["id"] == job["id"], done
        return done

    try:
        await quiet(export_and_import)
    finally:
        made.unlink(missing_ok=True)


AI_RECIPES: int = 1_000  # recepten in de receptindex (`offer_recipes`), elk met tien regels
_RECIPE_NUMBER: re.Pattern[str] = re.compile(r"^RECIPE (\d+):", re.MULTILINE)


def _recipe_rows(path: Path) -> list[tuple[str, str, str, str]]:
    """`AI_RECIPES` recepten voor de receptindex, met regels uit de namen van de aanbiedingen van AH: (bron, id, titel,
    regels)."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        titles: list[str] = [row[0] for row in conn.execute("SELECT title FROM offers WHERE store = 'ah' ORDER BY position")]
    return [
        ("mealie", f"recept-{number:04d}", f"Recept {number}",
         json.dumps([f"{100 + line} g {titles[(number * 10 + line) % len(titles)].lower()}" for line in range(10)]))
        for number in range(AI_RECIPES)
    ]  # fmt: skip


async def _ai_answer(provider: str, key: str, model: str, system: str, payload: str, **options: Any) -> tuple[Any, int]:
    """`ai_review._call` zonder AI: elk recept van de groep krijgt twee regels aan een aanbieding gekoppeld."""
    del provider, key, model, system, options
    numbers: list[int] = [int(found) for found in _RECIPE_NUMBER.findall(payload)]
    answer: list[dict[str, Any]] = [
        {"recipe": number, "matches": [{"line": 1, "product": number}, {"line": 2, "product": number + 40}]} for number in numbers
    ]
    return {"recipes": answer}, 1000 * len(numbers)


@pytest.mark.volume
async def test_an_ai_match_round_does_not_stall(volume_client: TestClientProtocol, volume_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # De ronde van de AI langs de recepten (`ai-match`): de aanbiedingen van deze week, de recepten die nog moeten, en per groep
    # van veertig recepten een antwoord om te bewaren. Elke poging begint zonder doorzochte recepten (`restored`).
    path: Path = volume_dir / volume.DB_NAME
    async with offers._connect():
        pass  # de tabellen van de receptindex
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.executemany("INSERT INTO offer_recipes (source, recipe_id, title, ingredients) VALUES (?, ?, ?, ?)", _recipe_rows(path))
        conn.commit()
    monkeypatch.setattr(ai_review, "active_provider", lambda: helpers.returned("openai"))
    monkeypatch.setattr(ai_review, "api_key", lambda provider: helpers.returned(("sleutel", "env")))
    monkeypatch.setattr(ai_review, "model_of", lambda provider: helpers.returned("model"))
    monkeypatch.setattr(ai_review, "_call", _ai_answer)

    async def ai_round() -> Any:
        await ai_match.start("ah", ai_match.MAX_RECIPES)
        await _finished("ai-match")
        result: Any = ai_match.progress()
        assert result["state"] == "done" and result["result"]["searched"] == ai_match.MAX_RECIPES, result
        assert result["result"]["matched"] > ai_match.MAX_RECIPES, result
        return result

    await quiet(ai_round, prepare=restored(path, ("ai_recipe_matches", "ai_recipe_runs")))


def _start_warming(client: TestClientProtocol) -> asyncio.Task[Any]:
    """De opwarmer van de start (`warm_at_start` in app.py), die de tests niet zelf laten lopen. Op een koude database: `cold`."""
    return asyncio.ensure_future(client.app.extensions["mealieshopper_warm_at_start"]())


def _warmed_stores() -> set[str]:
    return {store for _, store in prices._CATALOGUES}


@pytest.mark.volume
async def test_the_first_offers_during_warming_wait_on_their_own_store_only(
    volume_client: TestClientProtocol, volume_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """In productie kwam /api/offers?store=ah 8 s na de start binnen terwijl het opwarmen liep: 3017 ms, terwijl hij 40 s later 11 ms
    duurde. De opwarmer deed eerst alle catalogi en dan alle oordelen, dus de aanvraag deelde de twee rekenthreads (en de GIL) met
    de bouw van de catalogus van de andere winkels: op de volumedatabase 1,7 s waar de aanvraag zelf 0,9 s rekent. Nu doet de
    opwarmer AH eerst helemaal (catalogus en oordeel), en de aanvraag wacht op dat oordeel (`response_cache`) in plaats van er
    naast te rekenen: de andere winkels beginnen pas als ze klaar is."""

    async def action() -> tuple[Any, float, set[str]]:
        warming: asyncio.Task[Any] = _start_warming(volume_client)
        while "ah" not in _warmed_stores():  # het punt waarop de aanvraag van productie kwam: de catalogus staat er, het oordeel nog niet
            await asyncio.sleep(0.01)
        started: float = time.perf_counter()
        answer: Any = await _get(volume_client, "/api/offers?store=ah&week=2026-11-09")
        seconds: float = time.perf_counter() - started
        warmed: set[str] = _warmed_stores()
        await warming
        return answer, seconds, warmed

    # `quiet`: de bouw van een catalogus laat de GC lange rondes doen, en die telt de bewaker mee (zoals bij de koude aanvragen).
    # Bevroren zoals productie na de start (`frozen_like_production`): zonder dat liep elke volle ronde ook langs de verzamelde
    # suite, op de runner 89 tot 123 ms over 170.000 tot 270.000 objecten (PR #337, 2026-11-15). De app draait hier al
    # (`volume_client`), dus bevriest de test zelf.
    gc_watch.freeze_after_start()
    try:
        answer, seconds, warmed = await quiet(action, prepare=cold(volume_dir))
    finally:
        gc.unfreeze()
    assert answer["offers"]
    assert warmed == {"ah"}, f"de aanvraag deelde de rekenthreads met de catalogus van {sorted(warmed - {'ah'})}"
    # De tijd zoals de andere snelheidstests (`_judge_speed`): op CI alleen gemeld, want een runner is zo'n twee keer trager (op
    # PR #337 3,73 s tegen de grens van 1,5 s). De controle hierboven, dat de aanvraag alleen op AH wachtte, geldt overal.
    _judge_speed("eerste aanbiedingen tijdens het opwarmen", seconds * 1000, 1500, capsys)


@pytest.mark.volume
async def test_a_request_for_another_store_during_warming_goes_first(volume_client: TestClientProtocol, volume_dir: Path) -> None:
    """Vraagt een bezoeker Jumbo terwijl de opwarmer bij AH is, dan komt Jumbo na AH en vooraan de rest van de rij (Picnic stond
    eerder), zodat hij niet op vijf winkels wacht."""

    async def action() -> tuple[Any, set[str]]:
        warming: asyncio.Task[Any] = _start_warming(volume_client)
        await asyncio.sleep(0.05)
        answer: Any = await _get(volume_client, "/api/offers?store=jumbo&week=2026-11-09")
        warmed: set[str] = _warmed_stores()
        await warming
        return answer, warmed

    answer, warmed = await quiet(action, prepare=cold(volume_dir))
    assert answer["offers"]
    assert warmed <= {"ah", "jumbo"}, f"Jumbo wachtte op {sorted(warmed - {'ah', 'jumbo'})}"


@pytest.mark.volume
async def test_replacing_a_catalogue_frees_the_old_one_off_the_loop(volume_client: TestClientProtocol, volume_dir: Path) -> None:
    """Een catalogus van AH loslaten is een aanroep in C van 8 tot 17 ms (op een Raspberry Pi ruim 100 ms) die de GIL vasthoudt.
    Wordt hij vervangen, dan gaat hij in stukken weg in een thread (`prices._release_catalogue`), niet op de loop."""
    await prices.warm_catalogues(["ah"], today=volume.TODAY)
    key: tuple[str, str] = next(key for key in prices._CATALOGUES if key[1] == "ah")
    freed: list[tuple[int, int, int]] = []
    real: Callable[..., None] = prices._release_catalogue

    def spy(held: list[Any]) -> None:
        before: int = len(held[0].products)
        real(held)
        freed.append((threading.get_ident(), before, len(held)))

    # Een nieuwe versie zonder `_CATALOGUES` te legen: de volgende bouw vervangt de catalogus (`cold` leegt hem wel).
    await asyncio.to_thread(_execute, volume_dir / volume.DB_NAME, "UPDATE catalogue_versions SET products = products + 1")
    with mock.patch.object(prices, "_release_catalogue", spy):
        await prices.warm_catalogues(["ah"], today=volume.TODAY)
        await asyncio.gather(*(task for name, task in tasks.running().items() if name.startswith("release-catalogue")))
    assert len(freed) == 1, freed
    thread, before, _ = freed[0]
    assert thread != threading.get_ident(), "de oude catalogus ging op de loop weg"
    assert before > prices.CATALOGUE_RELEASE_PIECE, "te klein om het in stukken te meten"
    assert prices._CATALOGUES[key][2].products, "de nieuwe catalogus mag niet leeg zijn"


@pytest.mark.volume
async def test_a_catalogue_that_is_still_read_is_not_emptied(volume_client: TestClientProtocol, volume_dir: Path) -> None:
    """Een aanvraag in de threadpool kan de oude catalogus nog lezen, en `_catch_up` deelt zijn lijsten met de nieuwe: wat een
    ander nog vasthoudt, maakt `_release_catalogue` niet leeg."""
    await prices.warm_catalogues(["ah"], today=volume.TODAY)
    key: tuple[str, str] = next(key for key in prices._CATALOGUES if key[1] == "ah")
    reader: Any = prices._CATALOGUES[key][2]  # een lezer met de hele catalogus
    products: dict[str, Any] = reader.products  # en een lezer met alleen de producten
    before: tuple[int, int, int] = (len(reader.products), len(reader.twins), len(reader.receipts))
    prices._release_catalogue([reader])
    prices._release_catalogue([reader._replace()])
    assert (len(reader.products), len(reader.twins), len(reader.receipts)) == before
    assert len(products) == before[0]
    del reader, products
    prices._release_catalogue([prices._CATALOGUES.pop(key)[2]])  # de laatste lezer: nu wel in stukken weg


class _Counting(dict):
    """Een dict die telt hoe vaak `_release_catalogue` er een stuk uit haalt."""

    pops: int = 0

    def popitem(self) -> Any:
        type(self).pops += 1
        return super().popitem()


@pytest.mark.volume
def test_a_catalogue_nobody_reads_is_emptied_in_pieces() -> None:
    """De producten gaan een voor een uit de dict in stukken van `CATALOGUE_RELEASE_PIECE` (de loop kan tussen twee stukken de GIL
    krijgen), en de lijst bonregels ook: na afloop zijn ze leeg."""
    products: _Counting = _Counting({str(number): number for number in range(2 * prices.CATALOGUE_RELEASE_PIECE + 7)})
    receipts: list[Any] = [{"line": number} for number in range(prices.CATALOGUE_RELEASE_PIECE + 3)]
    twins: dict[str, tuple[str, ...]] = {"a": ("b",)}
    catalogue: Any = prices._Catalogue(receipts, products, None, twins)  # type: ignore[arg-type]
    del products, receipts, twins
    held: list[Any] = [catalogue]
    del catalogue
    prices._release_catalogue(held)
    assert _Counting.pops == 2 * prices.CATALOGUE_RELEASE_PIECE + 7
    assert held == []
