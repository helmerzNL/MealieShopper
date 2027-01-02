"""OIDC voor #353: alleen zelf gekoppelde lokale accounts, met dezelfde flowbescherming als DiscVault."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from helpers import db

from mealieshopper import auth, auth_password, oidc, users

ISSUER = "https://id.example.test/"
PUBLIC = "https://shop.example.test"
CLIENT_ID = "mealieshopper"
SECRET = "test-client-secret"
PASSWORD = "test-password-long-enough"
METADATA = {
    "issuer": ISSUER,
    "authorization_endpoint": ISSUER + "authorize",
    "token_endpoint": ISSUER + "token",
    "jwks_uri": ISSUER + "jwks",
    "token_endpoint_auth_methods_supported": ["client_secret_basic"],
}


@pytest.fixture(scope="session")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def provider(respx_mock, signing_key):
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    public["kid"] = "test"
    respx_mock.get(ISSUER + ".well-known/openid-configuration").respond(200, json=METADATA)
    respx_mock.get(ISSUER + "jwks").respond(200, json={"keys": [public]})
    return respx_mock


@pytest.fixture
async def owner(client, monkeypatch, provider):
    monkeypatch.setenv("PASSKEY_AUTH_ENABLED", "true")
    monkeypatch.setenv("MEALIESHOPPER_PUBLIC_BASE_URL", PUBLIC)
    for name in (
        "OIDC_ENABLED",
        "OIDC_ISSUER_URL",
        "OIDC_CLIENT_ID",
        "OIDC_CLIENT_SECRET",
        "OIDC_PROVIDER_NAME",
        "OIDC_GROUP_CLAIM",
        "OIDC_REQUIRED_GROUP",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(auth_password, "SCRYPT_N", 2**4)
    response = await client.post("/api/auth/password", json={"username": "admin", "password": PASSWORD})
    assert response.status_code == 200
    response = await client.put(
        "/api/server-settings/oidc",
        json={
            "enabled": True,
            "issuerUrl": ISSUER,
            "clientId": CLIENT_ID,
            "clientSecret": SECRET,
            "providerName": "Pocket ID",
        },
    )
    assert response.status_code == 200, await response.get_json()
    return client


async def start(client, *, link=False, expected_scope="openid profile email"):
    response = (
        await client.post("/api/auth/oidc/link", headers={"X-OIDC-Action": "link"}, json={}) if link else await client.get("/api/auth/oidc/start")
    )
    url = (await response.get_json())["url"] if link else response.headers["Location"]
    query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
    assert query["response_type"] == "code"
    assert query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == PUBLIC + oidc.CALLBACK_PATH
    assert query["scope"] == expected_scope
    return query


def issued_token(key, query, **changes):
    now = int(auth.utcnow().timestamp())
    claims = {"iss": ISSUER, "sub": "provider-user", "aud": CLIENT_ID, "iat": now, "exp": now + 300, "nonce": query["nonce"]}
    claims.update(changes)
    return {"id_token": jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"}), "access_token": "test-access", "token_type": "Bearer"}


async def callback(client, query):
    return await client.get(oidc.CALLBACK_PATH, query_string={"state": query["state"], "code": "test-code"})


async def link_identity(owner, provider, key, **claims):
    query = await start(owner, link=True)
    provider.post(ISSUER + "token").respond(200, json=issued_token(key, query, **claims))
    response = await callback(owner, query)
    assert response.headers["Location"] == "/profile/security?oidcLinked=1"
    return query


async def test_link_then_login_reuses_existing_owner_and_sends_pkce(owner, provider, signing_key):
    query = await link_identity(owner, provider, signing_key)
    exchange = provider.calls[-2].request
    body = parse_qs(exchange.content.decode())
    assert body["code"][0] == "test-code"
    assert body["redirect_uri"][0] == PUBLIC + oidc.CALLBACK_PATH
    verifier = body["code_verifier"][0]
    assert auth.b64url_encode(hashlib.sha256(verifier.encode()).digest()) == query["code_challenge"]
    assert exchange.headers["Authorization"].startswith("Basic ")
    status = await (await owner.get("/api/auth/status")).get_json()
    assert [item["issuer"] for item in status["oidcIdentities"]] == [ISSUER.rstrip("/")]
    await owner.post("/api/auth/logout")
    query = await start(owner)
    provider.post(ISSUER + "token").respond(200, json=issued_token(signing_key, query))
    response = await callback(owner, query)
    assert response.headers["Location"] == "/"
    status = await (await owner.get("/api/auth/status")).get_json()
    assert status["authenticated"] and status["userId"] == "owner" and status["role"] == "owner"
    assert len(await users.list_users()) == 1


async def test_unknown_subject_never_registers_or_links_by_email_or_name(owner, provider, signing_key):
    await owner.post("/api/auth/logout")
    query = await start(owner)
    provider.post(ISSUER + "token").respond(
        200, json=issued_token(signing_key, query, preferred_username="admin", email="admin@example.test", roles=["owner"])
    )
    response = await callback(owner, query)
    assert "oidcError=not_linked" in response.headers["Location"]
    assert not (await (await owner.get("/api/auth/status")).get_json())["authenticated"]
    assert len(await users.list_users()) == 1
    assert await oidc.identities("owner") == []


@pytest.mark.parametrize(
    "changes",
    [
        {"nonce": "different"},
        {"iss": "https://other.example.test/"},
        {"aud": "another-client"},
        {"exp": 1},
        {"iat": 9999999999},
        {"sub": ""},
        {"aud": [CLIENT_ID, "other"]},
        {"azp": "other"},
        {"at_hash": "wrong"},
    ],
)
async def test_invalid_id_tokens_do_not_link(owner, provider, signing_key, changes):
    query = await start(owner, link=True)
    provider.post(ISSUER + "token").respond(200, json=issued_token(signing_key, query, **changes))
    response = await callback(owner, query)
    assert "oidcError=invalid_" in response.headers["Location"]
    assert await oidc.identities("owner") == []


async def test_audience_list_with_matching_azp_is_accepted(owner, provider, signing_key):
    await link_identity(owner, provider, signing_key, aud=[CLIENT_ID, "another"], azp=CLIENT_ID)


async def test_signature_cannot_be_forged(owner, provider, signing_key):
    query = await start(owner, link=True)
    token = issued_token(signing_key, query)
    header, payload, signature = token["id_token"].split(".")
    signature = ("B" if signature[0] == "A" else "A") + signature[1:]
    token["id_token"] = ".".join((header, payload, signature))
    provider.post(ISSUER + "token").respond(200, json=token)
    assert "oidcError=invalid_token" in (await callback(owner, query)).headers["Location"]
    assert await oidc.identities("owner") == []


@pytest.mark.parametrize("algorithm", ["HS256", "none"])
async def test_shared_secret_and_unsigned_tokens_are_refused(owner, provider, algorithm):
    query = await start(owner, link=True)
    now = int(auth.utcnow().timestamp())
    claims = {"iss": ISSUER, "sub": "user", "aud": CLIENT_ID, "iat": now, "exp": now + 300, "nonce": query["nonce"]}
    encoded = jwt.encode(claims, SECRET if algorithm != "none" else None, algorithm=algorithm)
    provider.post(ISSUER + "token").respond(200, json={"id_token": encoded, "access_token": "test", "token_type": "Bearer"})
    response = await callback(owner, query)
    assert "oidcError=invalid_token" in response.headers["Location"]
    assert await oidc.identities("owner") == []


@pytest.mark.parametrize("groups", [None, "household", [], ["other"], {"household": True}])
async def test_required_group_is_checked_in_verified_id_token(owner, provider, signing_key, groups):
    await owner.put("/api/server-settings/oidc", json={"requiredGroup": "household"})
    query = await start(owner, link=True, expected_scope="openid profile email groups")
    provider.post(ISSUER + "token").respond(200, json=issued_token(signing_key, query, groups=groups))
    response = await callback(owner, query)
    assert "oidcError=group_required" in response.headers["Location"]
    assert await oidc.identities("owner") == []


@pytest.mark.parametrize(
    ("scopes_supported", "group_claim", "required_group", "expected_scope"),
    [
        (["openid", "profile", "email", "groups", "client_groups"], "groups", "", "openid profile email"),
        (["openid", "profile", "email", "groups", "client_groups"], "groups", "household", "openid profile email groups"),
        (["openid", "profile", "email", "groups", "client_groups"], "client_groups", "household", "openid profile email client_groups"),
        (["openid", "profile", "email", "groups"], "membership", "household", "openid profile email groups"),
        (["openid", "profile", "email"], "groups", "household", "openid profile email"),
        (None, "groups", "household", "openid profile email groups"),
        (None, "membership", "household", "openid profile email"),
    ],
)
async def test_required_group_requests_group_scope_from_discovery(owner, provider, scopes_supported, group_claim, required_group, expected_scope):
    metadata = dict(METADATA)
    if scopes_supported is not None:
        metadata["scopes_supported"] = scopes_supported
    provider.get(ISSUER + ".well-known/openid-configuration").respond(200, json=metadata)
    await owner.put("/api/server-settings/oidc", json={"groupClaim": group_claim, "requiredGroup": required_group})
    await start(owner, link=True, expected_scope=expected_scope)


async def test_custom_group_claim_is_checked_on_login_too(owner, provider, signing_key):
    await owner.put("/api/server-settings/oidc", json={"groupClaim": "membership", "requiredGroup": "household"})
    await link_identity(owner, provider, signing_key, membership=["household"])
    await owner.post("/api/auth/logout")
    query = await start(owner)
    provider.post(ISSUER + "token").respond(200, json=issued_token(signing_key, query, membership=[]))
    response = await callback(owner, query)
    assert "oidcError=group_required" in response.headers["Location"]
    assert not (await (await owner.get("/api/auth/status")).get_json())["authenticated"]


async def test_flow_is_hashed_encrypted_single_use_and_browser_bound(owner, app, provider, signing_key):
    query = await start(owner, link=True)
    async with auth.read() as conn:
        row = await conn.fetchone("SELECT * FROM oidc_flows")
    assert row["state_hash"] == oidc.digest(query["state"])
    assert row["nonce_hash"] == oidc.digest(query["nonce"])
    assert row["verifier"].startswith("gAAAA")
    stranger = app.test_client()
    response = await callback(stranger, query)
    assert "oidcError=invalid_browser" in response.headers["Location"]
    response = await callback(owner, query)
    assert "oidcError=invalid_state" in response.headers["Location"]
    assert await oidc.identities("owner") == []


async def test_success_and_exchange_failure_both_consume_the_flow(owner, provider, signing_key):
    query = await link_identity(owner, provider, signing_key)
    assert "oidcError=invalid_state" in (await callback(owner, query)).headers["Location"]
    query = await start(owner, link=True)
    provider.post(ISSUER + "token").respond(400, json={"error": "invalid_grant", "error_description": "must-not-leak"})
    response = await callback(owner, query)
    assert "oidcError=invalid_token" in response.headers["Location"]
    assert "must-not-leak" not in response.headers["Location"]
    assert "oidcError=invalid_state" in (await callback(owner, query)).headers["Location"]


async def test_expired_flow_is_refused_before_exchange(owner, provider):
    query = await start(owner, link=True)
    async with auth.connect() as conn:
        await conn.execute("UPDATE oidc_flows SET expires_at = ?", ((auth.utcnow() - timedelta(seconds=1)).isoformat(),))
        await conn.commit()
    assert "oidcError=invalid_state" in (await callback(owner, query)).headers["Location"]
    assert all(call.request.method != "POST" for call in provider.calls)


async def test_link_requires_same_session_and_cannot_steal_an_identity(owner, app, provider, signing_key):
    query = await start(owner, link=True)
    await owner.post("/api/auth/logout")
    await owner.post("/api/auth/password/login", json={"username": "admin", "password": PASSWORD})
    provider.post(ISSUER + "token").respond(200, json=issued_token(signing_key, query))
    assert "oidcError=session_changed" in (await callback(owner, query)).headers["Location"]
    await link_identity(owner, provider, signing_key)
    invite = await (await owner.post("/api/users/invites", json={"username": "anna"})).get_json()
    anna = app.test_client()
    assert (await anna.post("/api/invites/password", json={"token": invite["token"], "password": PASSWORD})).status_code == 200
    query = await start(anna, link=True)
    provider.post(ISSUER + "token").respond(200, json=issued_token(signing_key, query))
    assert "oidcError=identity_linked" in (await callback(anna, query)).headers["Location"]
    anna_status = await (await anna.get("/api/auth/status")).get_json()
    assert await oidc.identities(anna_status["userId"]) == []
    assert (await anna.get("/api/server-settings/oidc")).status_code == 403
    assert (await anna.put("/api/server-settings/oidc", json={"enabled": False})).status_code == 403


async def test_login_of_regular_user_never_uses_provider_roles(owner, app, provider, signing_key):
    invite = await (await owner.post("/api/users/invites", json={"username": "anna"})).get_json()
    anna = app.test_client()
    await anna.post("/api/invites/password", json={"token": invite["token"], "password": PASSWORD})
    await link_identity(anna, provider, signing_key, roles=["owner"], sub="anna-sub")
    await anna.post("/api/auth/logout")
    query = await start(anna)
    provider.post(ISSUER + "token").respond(200, json=issued_token(signing_key, query, roles=["owner"], sub="anna-sub"))
    assert (await callback(anna, query)).headers["Location"] == "/"
    status = await (await anna.get("/api/auth/status")).get_json()
    assert status["role"] == "user" and not status["isOwner"]
    assert (await anna.get("/api/users")).status_code == 403


async def test_settings_secrets_never_return_and_disabled_provider_keeps_local_login(owner, provider, signing_key):
    await link_identity(owner, provider, signing_key)
    saved = await (await owner.get("/api/server-settings/oidc")).get_json()
    assert saved["secretConfigured"] and "clientSecret" not in saved and SECRET not in json.dumps(saved)
    await owner.put("/api/server-settings/oidc", json={"clientSecret": "", "providerName": "Updated"})
    assert (await oidc.config()).clientSecret == SECRET
    assert SECRET not in await auth.get_setting(oidc.SETTING_SECRET)
    response = await owner.put("/api/server-settings/oidc", json={"clearSecret": True})
    assert response.status_code == 400
    assert (await oidc.config()).clientSecret == SECRET
    response = await owner.put("/api/server-settings/oidc", json={"enabled": False, "clearSecret": True})
    assert response.status_code == 200
    assert not (await oidc.config()).clientSecret
    await owner.post("/api/auth/logout")
    assert (await owner.post("/api/auth/password/login", json={"username": "admin", "password": PASSWORD})).status_code == 200
    status = await (await owner.get("/api/auth/status")).get_json()
    assert status["configured"] and not status["setupRequired"] and not status["methods"]["oidc"]


async def test_config_changes_invalidate_flows_and_environment_is_only_fallback(owner, monkeypatch):
    query = await start(owner, link=True)
    await owner.put("/api/server-settings/oidc", json={"providerName": "Another name"})
    assert "oidcError=invalid_state" in (await callback(owner, query)).headers["Location"]
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://environment.example.test")
    monkeypatch.setenv("OIDC_CLIENT_ID", "env-client")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "env-secret")
    assert (await oidc.config()).issuerUrl == ISSUER
    monkeypatch.setenv("OIDC_ENABLED", "false")
    response = await owner.put("/api/server-settings/oidc", json={"resetToEnv": True})
    assert response.status_code == 200
    assert (await oidc.config()).clientId == "env-client"


async def test_owner_button_name_reaches_anonymous_login_and_environment_remains_fallback(owner, monkeypatch):
    monkeypatch.setenv("OIDC_PROVIDER_NAME", "Environment name")
    response = await owner.put("/api/server-settings/oidc", json={"providerName": "Mijn Authentik"})
    assert response.status_code == 200
    assert (await response.get_json())["providerName"] == "Mijn Authentik"
    await owner.post("/api/auth/logout")
    status = await (await owner.get("/api/auth/status")).get_json()
    assert status["oidc"]["providerName"] == "Mijn Authentik"
    assert status["methods"]["oidc"] and status["methods"]["password"]
    assert (await owner.post("/api/auth/password/login", json={"username": "admin", "password": PASSWORD})).status_code == 200
    monkeypatch.setenv("OIDC_ENABLED", "false")
    response = await owner.put("/api/server-settings/oidc", json={"resetToEnv": True})
    assert response.status_code == 200
    assert (await response.get_json())["providerName"] == "Environment name"
    monkeypatch.delenv("OIDC_PROVIDER_NAME")
    assert (await oidc.config()).providerName == "OIDC"


async def test_invalid_metadata_and_urls_do_not_change_config_or_follow_redirects(owner, provider):
    before = await oidc.config()
    for url in ("http://private.internal", "https://user:secret@id.example.test", "https://id.example.test/?secret=x"):
        response = await owner.put("/api/server-settings/oidc", json={"issuerUrl": url})
        assert response.status_code == 400
        assert await oidc.config() == before
    for changed in ({"issuer": "https://wrong.example.test"}, {"jwks_uri": "http://private.internal/keys"}):
        provider.get(ISSUER + ".well-known/openid-configuration").respond(200, json={**METADATA, **changed})
        assert (await owner.put("/api/server-settings/oidc", json={"enabled": True})).status_code == 400
    provider.get(ISSUER + ".well-known/openid-configuration").respond(302, headers={"Location": "https://must-not-follow.example.test"})
    assert (await owner.put("/api/server-settings/oidc", json={"enabled": True})).status_code == 400
    assert not any("must-not-follow" in str(call.request.url) for call in provider.calls)


async def test_oidc_requires_explicit_public_url_but_loopback_is_allowed(owner, monkeypatch):
    monkeypatch.delenv("MEALIESHOPPER_PUBLIC_BASE_URL")
    status = await (await owner.get("/api/auth/status", headers={"Host": "attacker.example.test", "X-Forwarded-Proto": "https"})).get_json()
    assert not status["methods"]["oidc"] and status["oidc"]["error"] == "public_url_required"
    with pytest.raises(oidc.OidcError):
        oidc.https_url("http://192.168.1.10")
    assert oidc.https_url("http://localhost:8080") == "http://localhost:8080"


async def test_provider_outage_and_unlink_keep_the_app_locked_and_recoverable(owner, provider, signing_key):
    await link_identity(owner, provider, signing_key)
    provider.get(ISSUER + ".well-known/openid-configuration").mock(side_effect=httpx.ConnectError("must-not-leak"))
    response = await owner.get("/api/auth/oidc/start")
    assert "oidcError=provider_unavailable" in response.headers["Location"]
    response = await owner.delete("/api/auth/oidc/identity", headers={"X-OIDC-Action": "unlink"}, json={"issuer": ISSUER.rstrip("/")})
    assert response.status_code == 200
    assert await oidc.identities("owner") == []
    assert await auth.credentials_exist()


async def test_csrf_and_anonymous_configuration_are_refused(owner, app):
    anonymous = app.test_client()
    assert (await anonymous.get("/api/server-settings/oidc")).status_code == 401
    assert (await anonymous.put("/api/server-settings/oidc", json={"enabled": False})).status_code == 401
    assert (await owner.post("/api/auth/oidc/link", json={})).status_code == 403
    assert (
        await owner.post("/api/auth/oidc/link", headers={"X-OIDC-Action": "link", "Origin": "https://evil.example.test"}, json={})
    ).status_code == 403
    assert (await owner.put("/api/server-settings/oidc", headers={"Origin": "https://evil.example.test"}, json={"enabled": False})).status_code == 403


async def test_user_reset_and_deletion_remove_linked_identity_and_pending_flows(owner, provider, signing_key):
    await link_identity(owner, provider, signing_key)
    await start(owner, link=True)
    await users.clear_credentials("owner")
    assert await oidc.identities("owner") == []
    async with auth.read() as conn:
        assert not await conn.fetchone("SELECT 1 FROM oidc_flows")
    assert not (await (await owner.get("/api/auth/status")).get_json())["authenticated"]


def test_tokens_require_nonce_and_at_hash_access_token(signing_key):
    current = oidc.Config(True, ISSUER, CLIENT_ID, SECRET)
    token = issued_token(signing_key, {"nonce": "nonce"}, at_hash="bad")
    keys = {"keys": [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key())), "kid": "test"}]}
    for edited in ({**token, "access_token": ""}, {"id_token": ""}):
        with pytest.raises(oidc.OidcError):
            oidc.validated_claims(edited, keys, METADATA, current, oidc.digest("nonce"))


@pytest.mark.parametrize("url", ["https://id.example.test:invalid", "https://id.example.test:99999"])
def test_invalid_url_ports_return_a_safe_configuration_error(url):
    with pytest.raises(oidc.OidcError, match="invalid_url"):
        oidc.https_url(url)


@pytest.mark.parametrize("keys", [{}, {"keys": None}, {"keys": {}}, {"keys": []}, {"keys": [None]}])
def test_malformed_jwks_returns_a_safe_provider_error(signing_key, keys):
    token = issued_token(signing_key, {"nonce": "nonce"})
    current = oidc.Config(True, ISSUER, CLIENT_ID, SECRET)
    with pytest.raises(oidc.OidcError, match="invalid_provider"):
        oidc.validated_claims(token, keys, METADATA, current, oidc.digest("nonce"))


async def test_a_full_list_of_flows_makes_room_and_an_address_has_its_own_limit(owner, app, provider, monkeypatch):
    monkeypatch.setattr(oidc, "MAX_FLOWS", 3)
    linking = await start(owner, link=True)
    visitor = app.test_client()
    queries = [await start(visitor) for _ in range(4)]
    with closing(db()) as conn:
        left = {row[0] for row in conn.execute("SELECT state_hash FROM oidc_flows")}
    assert left == {oidc.digest(query["state"]) for query in (linking, *queries[2:])}

    away = {"X-Forwarded-For": "203.0.113.7"}
    for _ in range(oidc.STARTS_PER_ADDRESS):
        assert "oidcError" not in (await visitor.get("/api/auth/oidc/start", headers=away)).headers["Location"]
    refused = await visitor.get("/api/auth/oidc/start", headers=away)
    assert refused.headers["Location"] == "/?oidcError=too_many_attempts"
    for client, address in ((visitor, "203.0.113.8"), (owner, "203.0.113.7")):  # een ander adres, en een browser die hier al inlogde
        other = await client.get("/api/auth/oidc/start", headers={"X-Forwarded-For": address})
        assert other.headers["Location"].startswith(ISSUER)


async def test_linking_after_a_while_needs_a_confirmation(owner, app, provider):
    owner.set_cookie(
        "localhost", auth.SESSION_COOKIE_NAME, await auth.create_token("owner", "admin", auth_time=int(auth.utcnow().timestamp()) - 3600)
    )
    headers = {"X-OIDC-Action": "link"}
    refused = await owner.post("/api/auth/oidc/link", headers=headers, json={})
    assert (refused.status_code, (await refused.get_json())["confirmRequired"]) == (403, True)
    done = await owner.post("/api/auth/oidc/link", headers=headers, json={"confirm": {"password": PASSWORD}})
    assert (await done.get_json())["url"].startswith(ISSUER)
