"""Issue #354: zichtbare storingen, geen dubbele meldingen en herstel zonder accountgegevens."""

import asyncio
import json
import logging
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from quart.typing import TestClientProtocol as QuartClient

from mealieshopper import ah, auth, connector_status, crisp, jumbo, offers, picnic

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_app_login(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PASSKEY_AUTH_ENABLED", "false")


@pytest.mark.parametrize("store", offers.STORES)
async def test_offers_failure_is_visible_once_and_success_removes_it(
    store: str, client: QuartClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fetch = AsyncMock(side_effect=RuntimeError("secret response with token and email"))
    monkeypatch.setitem(offers.FETCHERS, store, fetch)
    monkeypatch.setattr(offers, "_fetch_personal", AsyncMock(return_value=([], None)))
    with caplog.at_level(logging.WARNING, logger=connector_status.__name__):
        for _ in range(3):
            result = await offers.sync_store(store)
            assert "error" in result
    response = await client.get("/api/connectors/status")
    assert response.headers["Cache-Control"] == "no-store"
    assert await response.get_json() == {"outages": [{"store": store, "reasons": ["unavailable"]}]}
    assert len([record for record in caplog.records if record.name == connector_status.__name__]) == 1
    assert "secret response" not in caplog.text
    fetch.side_effect = None
    fetch.return_value = []
    await offers.sync(store)
    assert await (await client.get("/api/connectors/status")).get_json() == {"outages": []}


@pytest.mark.parametrize(
    ("store", "module", "configured", "error"),
    [
        ("picnic", picnic, "configured_auth_key", picnic.PicnicAuthError),
        ("crisp", crisp, "configured_client_id", crisp.CrispAuthError),
    ],
)
async def test_expired_link_is_not_hidden_by_status_reads_and_unlink_clears_it(
    store, module, configured, error, client: QuartClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, configured, AsyncMock(return_value="saved-key"))
    call = AsyncMock(side_effect=error("private upstream text"))
    monkeypatch.setattr(module, "_call", call)
    with pytest.raises(error):
        await module._authed("GET", "/user")
    await module.status()
    assert connector_status.status() == {"outages": [{"store": store, "reasons": ["auth"]}]}
    call.side_effect = None
    call.return_value = ({}, None) if store == "picnic" else {}
    await module._authed("GET", "/user")
    assert connector_status.status() == {"outages": []}
    connector_status.failed(store, "api", "auth")
    await module.unlink()
    assert connector_status.status() == {"outages": []}


async def test_jumbo_graphql_errors_in_http_200_are_detected(client, respx_mock, monkeypatch) -> None:
    monkeypatch.setattr(jumbo, "get_access_token", AsyncMock(return_value="test-token"))
    route = respx_mock.post(jumbo.GRAPHQL_URL).respond(200, json={"errors": [{"message": "private upstream error"}]})
    with pytest.raises(RuntimeError):
        await jumbo._graphql("query Example { basket { id } }", {}, "Example")
    assert connector_status.status() == {"outages": [{"store": "jumbo", "reasons": ["unavailable"]}]}
    route.respond(200, json={"data": {"basket": {"id": "123"}}})
    await jumbo._graphql("query Example { basket { id } }", {}, "Example")
    assert connector_status.status() == {"outages": []}


@pytest.mark.parametrize("content", ["<html>maintenance</html>", "[]"])
async def test_unknown_graphql_responses_are_detected(content, client, respx_mock, monkeypatch) -> None:
    monkeypatch.setattr(jumbo, "get_access_token", AsyncMock(return_value="test-token"))
    respx_mock.post(jumbo.GRAPHQL_URL).respond(200, text=content)
    with pytest.raises(RuntimeError):
        await jumbo._graphql("query Example { basket { id } }", {}, "Example")
    respx_mock.post(f"{ah.AH_API_BASE}/graphql").respond(200, text=content)
    with pytest.raises(RuntimeError):
        await ah._graphql("token", "query Example { member { id } }", {}, "Example")
    assert connector_status.status() == {"outages": [{"store": "ah", "reasons": ["unavailable"]}, {"store": "jumbo", "reasons": ["unavailable"]}]}


async def test_crisp_verify_detects_expired_session_even_with_http_200(client, monkeypatch) -> None:
    monkeypatch.setattr(crisp, "configured_client_id", AsyncMock(return_value="key"))
    monkeypatch.setattr(crisp, "_call", AsyncMock(return_value={}))
    result = await crisp.status(verify=True)
    assert result["verified"] is False
    assert connector_status.status() == {"outages": [{"store": "crisp", "reasons": ["auth"]}]}


async def test_transport_failure_and_saved_token_failure_are_detected(client, monkeypatch) -> None:
    monkeypatch.setattr(crisp, "configured_client_id", AsyncMock(return_value="key"))
    monkeypatch.setattr(crisp, "_call", AsyncMock(side_effect=httpx.ReadTimeout("private URL")))
    with pytest.raises(httpx.ReadTimeout):
        await crisp._authed("GET", "/user")
    assert connector_status.status() == {"outages": [{"store": "crisp", "reasons": ["unreachable"]}]}
    monkeypatch.setattr(ah, "user_token_cache", None)
    monkeypatch.setattr(ah, "configured_refresh_token", AsyncMock(return_value="refresh"))
    monkeypatch.setattr(ah, "_request_json", AsyncMock(side_effect=ah.TokenRejected("private token")))
    with pytest.raises(ah.TokenRejected):
        await ah.get_user_token()
    assert {"store": "ah", "reasons": ["auth"]} in connector_status.status()["outages"]


async def test_unconfigured_accounts_do_not_report_outages(client, monkeypatch) -> None:
    for module, name in ((picnic, "configured_auth_key"), (crisp, "configured_client_id"), (jumbo, "configured_refresh_token")):
        monkeypatch.setattr(module, name, AsyncMock(return_value=""))
    for call in (picnic.get_offers, crisp.get_offers, jumbo.get_offers):
        with pytest.raises(RuntimeError):
            await call()
    assert connector_status.status() == {"outages": []}


async def test_successful_fallback_does_not_report_a_transient_failure(client, monkeypatch) -> None:
    monkeypatch.setattr(ah, "get_user_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(ah, "_graphql_partial", AsyncMock(side_effect=RuntimeError("old endpoint")))
    monkeypatch.setattr(ah, "_get_favorite_lists_rest", AsyncMock(return_value=[]))
    assert await ah.get_favorite_lists() == []
    assert connector_status.status() == {"outages": []}


async def test_recovery_only_clears_affected_scope_and_proven_authentication() -> None:
    connector_status.failed("ah", "personal", "auth")
    connector_status.failed("ah", "offers")
    connector_status.failed("lidl", "offers")

    @connector_status.observe("ah", "offers")
    async def public_success():
        return []

    await public_success()
    assert connector_status.status() == {"outages": [{"store": "ah", "reasons": ["auth"]}, {"store": "lidl", "reasons": ["unavailable"]}]}

    @connector_status.observe("ah", "account", authenticated=True)
    async def account_success():
        return {}

    await account_success()
    assert connector_status.status() == {"outages": [{"store": "lidl", "reasons": ["unavailable"]}]}


async def test_older_inflight_success_does_not_clear_a_newer_failure() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    @connector_status.observe("crisp", "api")
    async def slow_success():
        started.set()
        await release.wait()

    task = asyncio.create_task(slow_success())
    await started.wait()
    connector_status.failed("crisp", "api")
    release.set()
    await task
    assert connector_status.status() == {"outages": [{"store": "crisp", "reasons": ["unavailable"]}]}


async def test_status_requires_login_but_is_available_to_regular_users(client, monkeypatch) -> None:
    monkeypatch.setattr(auth, "auth_required", AsyncMock(return_value=True))
    monkeypatch.setattr(auth, "credentials_exist", AsyncMock(return_value=True))
    monkeypatch.setattr(auth, "current_user", AsyncMock(return_value=None))
    assert (await client.get("/api/connectors/status")).status_code == 401
    monkeypatch.setattr(auth, "current_user", AsyncMock(return_value={"id": "regular-user"}))
    assert (await client.get("/api/connectors/status")).status_code == 200


async def test_inflight_failure_does_not_recreate_an_unlinked_connector_outage() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    @connector_status.observe("crisp", "api", authenticated=True)
    async def slow_failure():
        started.set()
        await release.wait()
        raise RuntimeError("old session")

    task = asyncio.create_task(slow_failure())
    await started.wait()
    connector_status.unlinked("crisp")
    release.set()
    with pytest.raises(RuntimeError):
        await task
    assert connector_status.status() == {"outages": []}


async def test_unlinking_ah_keeps_public_offer_outages(client, monkeypatch) -> None:
    monkeypatch.delenv("AH_REFRESH_TOKEN", raising=False)
    connector_status.failed("ah", "offers")
    connector_status.failed("ah", "account", "auth")
    await ah.unlink()
    assert connector_status.status() == {"outages": [{"store": "ah", "reasons": ["unavailable"]}]}


@pytest.mark.skipif(not shutil.which("node"), reason="Node is not installed")
def test_web_banner_deduplication_recovery_language_and_logout() -> None:
    source = (ROOT / "static" / "connectors.js").read_text(encoding="utf-8")
    prelude = """
const assert = require("node:assert/strict");
let lang = "nl", replacements = 0, nextId = 0, requests = 0, reply;
const timers = new Map(), listeners = {};
const box = { hidden: true, children: [], replaceChildren(...children) { this.children = children; replacements++; } };
const $ = () => box;
const document = { hidden: false, createElement: () => ({}), addEventListener: (name, handler) => { listeners[name] = handler; } };
const window = { addEventListener: (name, handler) => { listeners[name] = handler; } };
const dictionaries = {};
const I18N = { add: (lang, messages) => { dictionaries[lang] = messages; } };
function t(key, params = {}) {
  return dictionaries[lang][key].replace(/\\{(\\w+)\\}/g, (_, name) => params[name]);
}
function setTimeout(fn, delay) { const id = ++nextId; timers.set(id, { fn, delay }); return id; }
function clearTimeout(id) { timers.delete(id); }
async function jsonFetch() { requests++; return await reply(); }
"""
    scenario = """
(async () => {
  reply = async () => ({ outages: [{ store: "picnic", reasons: ["auth"] }] });
  startConnectorStatus();
  await loadConnectorStatus();
  assert.equal(box.children.length, 1);
  assert.match(box.children[0].textContent, /Picnic.*opnieuw te koppelen/);
  const first = replacements;
  await loadConnectorStatus();
  assert.equal(replacements, first);
  assert.equal([...timers.values()][0].delay, 30000);
  document.hidden = true;
  const hiddenRequests = requests;
  await loadConnectorStatus();
  assert.equal(requests, hiddenRequests);
  assert.equal(box.hidden, false);
  document.hidden = false;
  lang = "en"; listeners["ms:languagechange"]();
  assert.match(box.children[0].textContent, /Picnic.*link again/);
  reply = async () => { throw new Error("offline"); };
  await loadConnectorStatus();
  assert.equal(box.hidden, false);
  reply = async () => ({ outages: [] });
  await loadConnectorStatus();
  assert.equal(box.hidden, true);
  let finish;
  reply = () => new Promise((resolve) => { finish = resolve; });
  const pending = loadConnectorStatus();
  stopConnectorStatus();
  finish({ outages: [{ store: "crisp", reasons: ["auth"] }] });
  await pending;
  assert.equal(box.hidden, true);
  assert.equal(timers.size, 0);
  const before = requests;
  await loadConnectorStatus();
  assert.equal(requests, before);
  console.log(JSON.stringify({ ok: true }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    dictionaries = "\n".join((ROOT / "static" / "i18n" / f"{lang}.js").read_text(encoding="utf-8") for lang in ("nl", "en"))
    result = subprocess.run(["node"], input=prelude + dictionaries + source + scenario, capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"ok": True}
