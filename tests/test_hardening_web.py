"""Uitgaande verzoeken voor een link van de gebruiker, het koppelen van Albert Heijn, foutteksten en de headers van de app."""

from __future__ import annotations

import datetime
import errno
import ipaddress
import json
import re
import shutil
import sqlite3
import ssl
import subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

import httpcore
import httpx
import pytest
import respx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from quart import Quart
from test_app_routes import STEP

from mealieshopper import ah, ah_pending, auth, error_message, http_client, mealie, security_headers, urls
from mealieshopper.app import create_app

if TYPE_CHECKING:  # niet bij de import: pytest zou TestClientProtocol voor een testklasse aanzien
    from quart.typing import TestClientProtocol

STATIC: Path = Path(__file__).resolve().parents[1] / "static"
PUBLIC_IP: str = "93.184.216.34"


@pytest.fixture(autouse=True)
def without_login(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PASSKEY_AUTH_ENABLED", "false")
    ah_pending._pending.clear()


def dns(monkeypatch: pytest.MonkeyPatch, *answers: list[str]) -> list[str]:
    """DNS geeft `answers` na elkaar, de laatste blijft gelden. Geeft de lijst met gevraagde namen."""
    asked: list[str] = []

    async def lookup(host: str, port: int) -> list[str]:
        asked.append(host)
        return answers[min(len(asked), len(answers)) - 1]

    monkeypatch.setattr(urls, "_lookup", lookup)
    return asked


# ---- Adressen


@pytest.mark.parametrize(
    ("address", "public"),
    [
        (PUBLIC_IP, True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("::ffff:93.184.216.34", True),
        ("64:ff9b::5db8:d822", True),
        ("10.0.0.5", False),
        ("172.16.0.1", False),
        ("192.168.1.20", False),
        ("127.0.0.1", False),
        ("0.0.0.0", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("::", False),
        ("fd00::1", False),
        ("fe80::1%eth0", False),
        ("::ffff:192.168.1.20", False),
        ("64:ff9b::c0a8:114", False),
        ("2002:c0a8:114::1", False),
        ("geen-adres", False),
    ],
)
def test_public_address(address: str, public: bool) -> None:
    assert urls.public_address(address) is public


@pytest.mark.parametrize("url", ["http://[::1", "http://voorbeeld.nl:99999/", "http://nas\\@voorbeeld.nl/", "ftp://voorbeeld.nl/", "//voorbeeld.nl/"])
def test_an_impossible_link_is_refused(url: str) -> None:
    with pytest.raises(urls.UnsafeUrl):
        urls.public_http_url(url)


async def test_a_real_lookup_goes_through_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    assert "127.0.0.1" in await urls._lookup("localhost", 80)


# ---- Importeren via de route


async def import_url(client: TestClientProtocol, url: str) -> tuple[int, dict[str, Any]]:
    reply = await client.post("/api/mealie/import", json={"url": url})
    return reply.status_code, await reply.get_json()


@pytest.mark.parametrize("answer", [["192.168.1.20"], [PUBLIC_IP, "10.0.0.5"], ["::ffff:127.0.0.1"]])
async def test_a_name_that_points_to_the_own_network_is_not_imported(
    client: TestClientProtocol, monkeypatch: pytest.MonkeyPatch, answer: list[str]
) -> None:
    dns(monkeypatch, answer)
    with mock.patch.object(mealie, "import_from_url", new_callable=mock.AsyncMock) as imported:
        status, body = await import_url(client, "https://recepten.example.org/soep")
    assert (status, "openbaar" in body["error"]) == (400, True)
    imported.assert_not_called()


async def test_a_name_dns_does_not_know_gives_a_clear_message(client: TestClientProtocol, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(urls, "_lookup", mock.AsyncMock(side_effect=OSError("onbekend")))
    status, body = await import_url(client, "https://recepten.example.org/soep")
    assert (status, body["error"]) == (400, urls.UNKNOWN_MESSAGE)
    # Achter een proxy zoekt de proxy de naam op: dan houdt een DNS die hier niets weet, het importeren niet tegen.
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    with (
        mock.patch.object(mealie, "import_from_url", new_callable=mock.AsyncMock, return_value="soep"),
        mock.patch.object(mealie, "recipe_page_url", new_callable=mock.AsyncMock, return_value="https://m.example/soep"),
    ):
        assert (await import_url(client, "https://recepten.example.org/soep"))[0] == 200


MEALIE: str = "http://192.168.1.10:9000"


@pytest.fixture
def linked_mealie(monkeypatch: pytest.MonkeyPatch) -> None:
    """Een Mealie op het eigen netwerk."""
    monkeypatch.setenv("MEALIE_URL", MEALIE)
    monkeypatch.setenv("MEALIE_API_TOKEN", "t")
    monkeypatch.setattr(mealie, "parse_imported_ingredients", mock.AsyncMock(side_effect=lambda slug, *_: slug))
    monkeypatch.setattr(mealie, "recipe_page_url", mock.AsyncMock(return_value=f"{MEALIE}/g/thuis/r/soep"))


async def test_a_page_is_fetched_and_goes_to_a_mealie_on_the_own_network(
    client: TestClientProtocol, respx_mock: respx.MockRouter, linked_mealie: None
) -> None:
    respx_mock.post(f"{MEALIE}/api/recipes/create/url").respond(400, text="nee")
    respx_mock.get("https://example.org/soep").respond(301, headers={"Location": "https://www.example.org/soep"})
    respx_mock.get("https://www.example.org/soep").respond(200, text="<html>recept</html>")
    saved = respx_mock.post(f"{MEALIE}/api/recipes/create/html-or-json").respond(201, json="soep")
    assert (await import_url(client, "https://example.org/soep"))[0] == 200
    assert json.loads(saved.calls.last.request.content)["data"] == "<html>recept</html>"


@pytest.mark.parametrize("target", ["http://192.168.1.1/", "http://localhost:9000/", "http://router.lan/", "http://binnen.example.org/"])
async def test_a_redirect_to_the_own_network_is_not_followed(
    client: TestClientProtocol, respx_mock: respx.MockRouter, linked_mealie: None, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    async def lookup(host: str, port: int) -> list[str]:
        return ["10.0.0.5"] if host == "binnen.example.org" else [PUBLIC_IP]

    monkeypatch.setattr(urls, "_lookup", lookup)
    respx_mock.post(f"{MEALIE}/api/recipes/create/url").respond(400, text="nee")
    respx_mock.get("https://example.org/soep").respond(302, headers={"Location": target})
    inside = respx_mock.get(target).respond(200, text="binnen")
    status, body = await import_url(client, "https://example.org/soep")
    assert (status, inside.called) == (424, False)
    assert "eigen netwerk" in body["error"]


async def test_the_number_of_redirects_is_limited(respx_mock: respx.MockRouter) -> None:
    page = respx_mock.get("https://example.org/soep").respond(302, headers={"Location": "https://example.org/soep"})
    async with http_client.session("test", public_only=True) as session:
        with pytest.raises(httpx.TooManyRedirects):
            await session.get("https://example.org/soep")
    assert page.call_count == http_client.PUBLIC_REDIRECTS + 1


async def test_local_imports_can_be_allowed(
    client: TestClientProtocol, respx_mock: respx.MockRouter, linked_mealie: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    dns(monkeypatch, ["192.168.1.30"])
    respx_mock.post(f"{MEALIE}/api/recipes/create/url").respond(400, text="nee")
    respx_mock.get("http://recepten.lan/soep").respond(200, text="<html>recept</html>")
    respx_mock.post(f"{MEALIE}/api/recipes/create/html-or-json").respond(201, json="soep")
    assert (await import_url(client, "http://recepten.lan/soep"))[0] == 400
    monkeypatch.setenv("MEALIESHOPPER_ALLOW_LOCAL_IMPORTS", "true")
    assert (await import_url(client, "http://recepten.lan/soep"))[0] == 200
    assert (await import_url(client, "file:///etc/hosts"))[0] == 400, "http en https blijven de enige soorten"


# ---- De verbinding zelf


class FakeNetwork(httpcore.AsyncNetworkBackend):
    """Onthoudt waarheen er verbonden wordt; een adres in `down` antwoordt niet."""

    def __init__(self, down: tuple[str, ...] = ()) -> None:
        self.down: tuple[str, ...] = down
        self.tried: list[str] = []

    async def connect_tcp(self, host: str, port: int, **kwargs: Any) -> Any:
        self.tried.append(host)
        if host in self.down:
            raise httpcore.ConnectError("geen verbinding")
        return "verbonden"


async def test_the_connection_goes_to_the_checked_address(monkeypatch: pytest.MonkeyPatch) -> None:
    dns(monkeypatch, ["2606:2800:220:1:248:1893:25c8:1946", PUBLIC_IP])
    network = FakeNetwork(down=(PUBLIC_IP,))
    assert await http_client._PublicBackend(network).connect_tcp("example.org", 443) == "verbonden"
    assert network.tried == [PUBLIC_IP, "2606:2800:220:1:248:1893:25c8:1946"], "een IP-adres, geen naam; IPv4 eerst"


async def test_an_answer_that_changes_after_the_check_makes_no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    dns(monkeypatch, [PUBLIC_IP], ["127.0.0.1"])
    network = FakeNetwork()
    monkeypatch.setattr(httpcore, "AnyIOBackend", lambda: network)
    async with http_client.session("test", public_only=True) as session:
        with pytest.raises(urls.UnsafeUrl):
            await session.get("http://example.org/")
    assert network.tried == []


def certificate(folder: Path, name: str) -> tuple[Path, Path]:
    """Een zelfondertekend certificaat voor `name`, met zijn sleutel."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    made = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = folder / "cert.pem", folder / "key.pem"
    cert_file.write_bytes(made.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_file, key_file


@pytest.fixture
async def tls_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[int, dict[str, str]]]:
    """Een https-server op deze machine met een certificaat voor recepten.example. Voor deze test telt loopback als openbaar."""
    import asyncio

    seen: dict[str, str] = {}
    cert_file, key_file = certificate(tmp_path, "recepten.example")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)
    context.sni_callback = lambda _sock, name, _context: seen.update(sni=name)

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head: str = (await reader.readuntil(b"\r\n\r\n")).decode()
        seen["host"] = next(line for line in head.split("\r\n") if line.lower().startswith("host:")).partition(":")[2].strip()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\nConnection: close\r\n\r\nrecept")
        await writer.drain()
        writer.close()

    monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))
    monkeypatch.setattr(urls, "public_address", lambda address: address == "127.0.0.1" or ipaddress.ip_address(address).is_global)
    dns(monkeypatch, ["127.0.0.1"])
    server = await asyncio.start_server(answer, "127.0.0.1", 0, ssl=context)
    yield server.sockets[0].getsockname()[1], seen
    server.close()


async def test_https_keeps_the_name_in_host_sni_and_the_certificate(tls_server: tuple[int, dict[str, str]]) -> None:
    port, seen = tls_server
    async with http_client.session("test", public_only=True) as session:
        assert (await session.get(f"https://recepten.example:{port}/soep")).text == "recept"
        assert seen == {"sni": "recepten.example", "host": f"recepten.example:{port}"}
        with pytest.raises(httpx.ConnectError, match="(?i)certificate"):
            await session.get(f"https://anders.example:{port}/soep")


# ---- Albert Heijn koppelen


CODE: dict[str, str] = {"code": "abc"}
SAME: dict[str, str] = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def exchange(monkeypatch: pytest.MonkeyPatch) -> mock.AsyncMock:
    called = mock.AsyncMock(return_value={})
    monkeypatch.setattr(ah, "exchange_and_store_oauth_code", called)
    return called


@pytest.mark.parametrize("path", ["/api/ah/auth/callback", "/api/ah/auth/proxy/callback"])
async def test_a_code_counts_once_and_only_after_starting_in_this_browser(
    app: Quart, client: TestClientProtocol, exchange: mock.AsyncMock, path: str
) -> None:
    refused = await client.get(path, query_string=CODE)
    assert refused.headers["Location"].startswith("/?ah_error=Het+koppelen+is+hier+niet+gestart")
    started = await client.get("/api/ah/auth/start", headers=SAME)
    assert started.headers["Location"] == ah.login_url(), "het adres bij AH is niet veranderd"
    cookie: str = started.headers["Set-Cookie"]
    assert all(part in cookie for part in ("ms_ah_link=", "HttpOnly", "SameSite=Lax", "Path=/api/ah/auth")), cookie
    other = await app.test_client().get(path, query_string=CODE)
    assert "ah_error" in other.headers["Location"], "een andere browser"
    exchange.assert_not_called()
    assert (await client.get(path, query_string=CODE)).headers["Location"] == "/?ah_connected=1"
    exchange.assert_awaited_once()
    assert "ah_error" in (await client.get(path, query_string=CODE)).headers["Location"], "een poging telt een keer"
    exchange.assert_awaited_once()


async def test_a_started_link_expires(client: TestClientProtocol, exchange: mock.AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    await client.get("/api/ah/auth/start", headers=SAME)
    later: float = ah_pending.time.time() + ah_pending.MAX_AGE_SECONDS + 1
    monkeypatch.setattr(ah_pending.time, "time", lambda: later)
    assert "ah_error" in (await client.get("/api/ah/auth/callback", query_string=CODE)).headers["Location"]
    exchange.assert_not_called()


async def test_a_started_link_belongs_to_the_user_who_started_it(
    client: TestClientProtocol, exchange: mock.AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.get("/api/ah/auth/start", headers=SAME)
    monkeypatch.setattr(auth, "acting_user_id", mock.AsyncMock(return_value="iemand-anders"))
    assert "ah_error" in (await client.get("/api/ah/auth/callback", query_string=CODE)).headers["Location"]
    exchange.assert_not_called()


@pytest.mark.parametrize(
    ("headers", "counts"),
    [
        ({"Sec-Fetch-Site": "same-origin"}, True),
        ({"Sec-Fetch-Site": "none"}, True),
        ({"Sec-Fetch-Site": "cross-site", "Referer": "http://localhost/"}, False),
        ({"Referer": "http://localhost/settings"}, True),  # http op het eigen netwerk: geen Sec-Fetch-Site
        ({"Referer": "https://elders.example/"}, False),
        ({"Referer": "http://[half"}, False),
        ({}, False),
    ],
)
async def test_only_a_click_in_the_app_starts_linking(client: TestClientProtocol, headers: dict[str, str], counts: bool) -> None:
    reply = await client.get("/api/ah/auth/start", headers=headers)
    assert reply.headers["Location"] == ah.login_url(), "inloggen bij AH en de regel plakken kan altijd"
    assert ("Set-Cookie" in reply.headers) is counts


async def test_the_login_proxy_works_only_while_linking(client: TestClientProtocol, respx_mock: respx.MockRouter, exchange: mock.AsyncMock) -> None:
    page = respx_mock.get(STEP).respond(200, text="ok", headers={"Service-Worker-Allowed": "/", "Clear-Site-Data": '"*"', "X-Spam": "eggs"})
    assert (await client.get("/api/ah/auth/proxy/login/step")).status_code == 403
    assert not page.called
    await client.get("/api/ah/auth/start", headers=SAME)
    reply = await client.get("/api/ah/auth/proxy/login/step")
    assert (reply.status_code, reply.headers["X-Spam"]) == (200, "eggs")
    assert "Cookie" not in page.calls.last.request.headers, "de cookie van het koppelen gaat niet naar AH"
    assert not {"Service-Worker-Allowed", "Clear-Site-Data"} & set(reply.headers.keys())
    await client.get("/api/ah/auth/proxy/callback", query_string=CODE)
    assert (await client.get("/api/ah/auth/proxy/login/step")).status_code == 403, "na het koppelen is het klaar"


async def test_pasting_a_line_needs_no_started_link(client: TestClientProtocol, exchange: mock.AsyncMock) -> None:
    reply = await client.post("/api/ah/auth", json={"code": "appie://login-exit?code=abc"})
    assert (reply.status_code, (await reply.get_json())["connected"]) == (200, True)
    exchange.assert_awaited_once_with("abc")


# ---- Foutteksten


async def test_a_storage_error_shows_no_path_or_error_text(app: Quart, client: TestClientProtocol, caplog: pytest.LogCaptureFixture) -> None:
    for failure in (sqlite3.OperationalError("no such table: users"), PermissionError(errno.EACCES, "Permission denied", "/data/auth.sqlite3")):
        with mock.patch.object(auth, "current_user", side_effect=failure):
            reply = await client.get("/api/auth/status")
        assert reply.status_code == 503
        assert await reply.get_json() == {"error": error_message.storage()}
        assert str(failure) in caplog.text


async def test_a_route_that_shows_errors_hides_those_of_the_storage(client: TestClientProtocol) -> None:
    async def error_of(failure: Exception) -> str:
        with mock.patch.object(mealie, "get_meal_plan_with_recipes", side_effect=failure):
            reply = await client.get("/api/mealplan?start=a&end=b")
        assert reply.status_code == 424
        return str((await reply.get_json())["error"])

    assert await error_of(RuntimeError("Mealie antwoordde met 401")) == "Mealie antwoordde met 401"
    assert await error_of(sqlite3.OperationalError("no such column: x")) == error_message.storage()
    assert await error_of(KeyError("items")) == "Fout bij ophalen weekmenu"


def test_shown_keeps_own_messages_without_the_data_folder(data_dir: Path) -> None:
    assert error_message.shown(PermissionError("Alleen de beheerder")) == "Alleen de beheerder"
    assert error_message.shown(LookupError("AH is niet gekoppeld")) == "AH is niet gekoppeld"
    assert error_message.shown(RuntimeError(f"stuk: {data_dir}/auth.sqlite3")) == "stuk: /data/auth.sqlite3"
    assert "geheim" not in error_message.shown(RuntimeError("Authorization: Bearer geheim"))


# ---- Headers


async def test_every_answer_has_the_headers(client: TestClientProtocol) -> None:
    for path in ("/", "/healthz", "/static/app.js", "/api/bestaat-niet", "/recipes"):
        reply = await client.get(path)
        assert reply.headers["X-Content-Type-Options"] == "nosniff", path
        assert reply.headers["Referrer-Policy"] == "same-origin", path
        assert "Content-Security-Policy" not in reply.headers, "zonder instelling blijft een dashboard werken"
        assert "X-Frame-Options" not in reply.headers, path


async def test_frame_ancestors_can_be_set(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEALIESHOPPER_FRAME_ANCESTORS", "self http://homeassistant.local:8123")
    app: Quart = create_app()

    @app.get("/healthz/streng")
    async def strict() -> tuple[str, int, dict[str, str]]:
        return "", 200, {"Content-Security-Policy": "frame-ancestors 'none'"}

    client = app.test_client()
    assert (await client.get("/")).headers["Content-Security-Policy"] == "frame-ancestors 'self' http://homeassistant.local:8123"
    assert (await client.get("/healthz/streng")).headers["Content-Security-Policy"] == "frame-ancestors 'none'", "een strengere waarde blijft"


@pytest.mark.parametrize(
    ("value", "policy"),
    [
        ("", ""),
        ("  ", ""),
        ("'self'", "frame-ancestors 'self'"),
        ("none", "frame-ancestors 'none'"),
        ("none self", "frame-ancestors 'self'"),
        ("https://*.example.nl, http://192.168.1.5:8123/", "frame-ancestors https://*.example.nl http://192.168.1.5:8123/"),
        ("*", "frame-ancestors *"),
        ("http://a.nl;script-src", "frame-ancestors 'self'"),
        ("http://a.nl;x https://b.nl", "frame-ancestors https://b.nl"),
    ],
)
def test_frame_ancestors(value: str, policy: str) -> None:
    assert security_headers.frame_ancestors(value) == policy


# ---- Links in de interface


def function_source(name: str) -> str:
    found = re.search(rf"^function {name}\(.*?^}}$", (STATIC / "app.js").read_text(encoding="utf-8"), re.S | re.M)
    assert found, name
    return found.group(0)


def in_node(script: str) -> Any:
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.skipif(not shutil.which("node"), reason="Node is niet geïnstalleerd")
def test_safe_url_keeps_web_addresses_and_paths() -> None:
    kept: list[str] = ["https://www.ah.nl/x?a=1&b=2", "HTTP://192.168.1.10:9000/g/thuis/r/soep", "/api/mealie/images/1", "/"]
    dropped: list[Any] = [
        "javascript:void(0)",
        " JavaScript:void(0)",
        "java\nscript:void(0)",
        "data:text/html,x",
        "vbscript:x",
        "//x.nl",
        "x",
        "",
        None,
    ]
    values: str = json.dumps(kept + dropped)
    result = in_node(f"{function_source('safeUrl')}\nconsole.log(JSON.stringify({values}.map(safeUrl)));")
    assert result == kept + [""] * len(dropped)


@pytest.mark.skipif(not shutil.which("node"), reason="Node is niet geïnstalleerd")
def test_a_photo_with_another_kind_of_address_is_left_out() -> None:
    script = (
        "const window = { location: { origin: 'http://localhost' } }; const STORE_IMAGE_HOSTS = [];\n"
        f"{function_source('storeImage')}\n"
        "console.log(JSON.stringify(['javascript:void(0)', '/api/images/x', 'https://a.nl/b.jpg'].map(storeImage)));"
    )
    assert in_node(script) == ["", "/api/images/x", "https://a.nl/b.jpg"]


def test_every_address_from_data_goes_through_the_helper() -> None:
    """Een `href` of `src` met een veld van een recept, product of antwoord: via `safeUrl` of `storeImage`. De paden die de app zelf
    maakt (`row.href`, `priceHistoryPath`, ...) en de https-controle van de export hebben dat niet nodig."""
    own: Callable[[str], bool] = lambda text: bool(re.match(r"(safeUrl|storeImage|priceHistoryPath|offersPath|itemsStorePath)\(", text))
    allowed: set[str] = {"row.href", "line.href", "href", "path", "setup.otpauthUri", "app.js:url", "shared_links_export.js:url"}
    loose: list[str] = []
    for script in sorted(STATIC.glob("*.js")):
        for text in re.findall(r"""\b(?:href|src)="\$\{(?:escapeHtml\()?([^}]*)""", script.read_text(encoding="utf-8")):
            name: str = text.rstrip(")")
            if not own(text) and name not in allowed and f"{script.name}:{name}" not in allowed:
                loose.append(f"{script.name}: {text}")
    assert loose == []


def test_the_owner_reads_what_an_invited_user_shares() -> None:
    page: str = (STATIC.parent / "templates" / "index.html").read_text(encoding="utf-8")
    assert page.index('data-i18n="users.invite_shared"') < page.index('id="invite-create-form"')
