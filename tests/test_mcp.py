import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

os.environ["PASSKEY_AUTH_ENABLED"] = "false"

from helpers import AppTestCase, db, returned, run  # noqa: E402

from mealieshopper import (  # noqa: E402
    ah,
    ah_lists,
    ah_recipes,
    auth,
    auth_password,
    crisp,
    image_cache,
    mcp,
    mealie,
    oauth,
    picnic,
    picnic_recipes,
    recipe_nutrition,
)
from mealieshopper.app import create_app  # noqa: E402

PASSWORD = "koffie-met-melk-42"
ANNA = "een-heel-ander-wachtwoord"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
BASE = "http://localhost"
MCP_URL = BASE + "/mcp"


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class McpTestCase(AppTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"PASSKEY_AUTH_ENABLED": "true", "MEALIESHOPPER_DATA_DIR": tmp.name, "MEALIESHOPPER_AUTH_SECRET": "test-secret"},
        )
        env.start()
        self.addCleanup(env.stop)
        cost = mock.patch.object(auth_password, "SCRYPT_N", 2**4)
        cost.start()
        self.addCleanup(cost.stop)
        self.app = create_app()
        self.admin = self.client_for(self.app)
        await self.admin.post("/api/auth/password", json={"username": "admin", "password": PASSWORD})

    async def join(self, name="anna", password=ANNA):
        token = (await self.admin.post("/api/users/invites", json={"username": name})).get_json()["token"]
        client = self.client_for(self.app)
        await client.post("/api/invites/password", json={"token": token, "password": password})
        return client

    async def register(self, uris=(REDIRECT,), name="Claude"):
        response = await self.client_for(self.app).post("/oauth/register", json={"client_name": name, "redirect_uris": list(uris)})
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["client_id"]

    async def authorize(self, user, client_id, challenge, **extra):
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "resource": MCP_URL,
            **extra,
        }
        page = await user.get("/oauth/authorize", query_string=params)
        self.assertEqual(page.status_code, 200, page.get_data(as_text=True)[:300])
        signed = re.search(r'name="request" value="([^"]+)"', page.get_data(as_text=True)).group(1)
        return signed

    async def grant(self, user=None, client_id=None):
        """Doorloop de hele OAuth-stroom en geef (tokens, client_id) terug."""
        user = user or self.admin
        client_id = client_id or await self.register()
        verifier, challenge = pkce()
        signed = await self.authorize(user, client_id, challenge)
        done = await user.post("/oauth/authorize", data={"request": signed, "decision": "allow"})
        self.assertEqual(done.status_code, 302)
        query = parse_qs(urlsplit(done.headers["Location"]).query)
        self.assertEqual(query["state"], ["xyz"])
        token = await self.client_for(self.app).post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        )
        self.assertEqual(token.status_code, 200, token.get_json())
        return token.get_json(), client_id

    async def rpc(self, token, method, params=None, request_id=1, **kwargs):
        body = {
            "jsonrpc": "2.0",
            "method": method,
            **({"id": request_id} if request_id is not None else {}),
            **({"params": params} if params is not None else {}),
        }
        return await self.client_for(self.app).post("/mcp", json=body, headers={"Authorization": f"Bearer {token}"}, **kwargs)

    async def call(self, token, name, arguments=None):
        reply = (await self.rpc(token, "tools/call", {"name": name, "arguments": arguments or {}})).get_json()
        return reply["result"]


class AvailabilityTest(McpTestCase):
    async def test_off_without_login(self):
        with mock.patch.dict(os.environ, {"PASSKEY_AUTH_ENABLED": "false"}):
            self.assertEqual(await mcp.enabled(), (False, "no_login"))
            self.assertEqual((await self.client_for(self.app).post("/mcp", json={})).status_code, 404)
            self.assertEqual((await self.client_for(self.app).get("/.well-known/oauth-authorization-server")).status_code, 404)
            self.assertEqual((await self.client_for(self.app).post("/oauth/register", json={"redirect_uris": [REDIRECT]})).status_code, 404)

    async def test_can_be_switched_off(self):
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_MCP": "false"}):
            self.assertEqual(await mcp.enabled(), (False, "disabled"))
            self.assertEqual((await self.client_for(self.app).post("/mcp", json={})).status_code, 404)
            status = (await self.admin.get("/api/mcp/status")).get_json()
            self.assertEqual((status["enabled"], status["reason"]), (False, "disabled"))

    def test_on_with_login(self):
        self.assertEqual(run(mcp.enabled()), (True, ""))


class MetadataTest(McpTestCase):
    async def test_protected_resource_and_authorization_server(self):
        client = self.client_for(self.app)
        resource = (await client.get("/.well-known/oauth-protected-resource")).get_json()
        self.assertEqual((resource["resource"], resource["authorization_servers"]), (MCP_URL, [BASE]))
        self.assertEqual((await client.get("/.well-known/oauth-protected-resource/mcp")).get_json(), resource)
        meta = (await client.get("/.well-known/oauth-authorization-server")).get_json()
        self.assertEqual(meta["issuer"], BASE)
        self.assertEqual(meta["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(meta["token_endpoint_auth_methods_supported"], ["none"])
        for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint", "revocation_endpoint"):
            self.assertTrue(meta[key].startswith(BASE + "/oauth/"), key)

    async def test_public_base_url_is_used_behind_a_proxy(self):
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_PUBLIC_BASE_URL": "https://shop.example.com"}):
            meta = (await self.client_for(self.app).get("/.well-known/oauth-authorization-server")).get_json()
            self.assertEqual(meta["issuer"], "https://shop.example.com")
            self.assertEqual(
                (await self.client_for(self.app).get("/.well-known/oauth-protected-resource")).get_json()["resource"], "https://shop.example.com/mcp"
            )

    async def test_cors_for_token_and_metadata(self):
        client = self.client_for(self.app)
        response = await client.options("/oauth/token")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response.headers["Access-Control-Allow-Origin"], "*")
        self.assertIn("Authorization", response.headers["Access-Control-Allow-Headers"])
        self.assertEqual((await client.get("/.well-known/oauth-authorization-server")).headers["Access-Control-Allow-Origin"], "*")
        self.assertNotIn("Access-Control-Allow-Origin", (await client.get("/api/about")).headers)


class RegistrationTest(McpTestCase):
    def test_redirect_uri_rules(self):
        good = [
            "https://claude.ai/api/mcp/auth_callback",
            "http://localhost:33418/callback",
            "http://127.0.0.1/cb",
            "http://[::1]:8000/cb",
            "vscode://ms-vscode.cursor/auth",
            "cursor://anysphere.cursor-mcp/oauth/callback",
        ]
        bad = [
            "http://evil.example.com/cb",
            "javascript:alert(1)",
            "data:text/html,x",
            "file:///etc/passwd",
            "https://claude.ai/cb#frag",
            "",
            "/relative",
            "https://",
            "http://localhost.evil.com/cb",
            "ftp://x.example.com/",
        ]
        for uri in good:
            self.assertTrue(oauth.valid_redirect_uri(uri), uri)
        for uri in bad:
            self.assertFalse(oauth.valid_redirect_uri(uri), uri)
        self.assertFalse(oauth.valid_redirect_uri(None))
        self.assertFalse(oauth.valid_redirect_uri("https://x.example/" + "a" * 2100))

    async def test_registration_validates_the_request(self):
        client = self.client_for(self.app)
        for body in (
            {},
            {"redirect_uris": []},
            {"redirect_uris": ["http://evil.example.com/"]},
            {"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_basic"},
            {"redirect_uris": [REDIRECT], "grant_types": ["password"]},
            {"redirect_uris": ["https://a.example/%d" % i for i in range(11)]},
        ):
            response = await client.post("/oauth/register", json=body)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn("error", response.get_json())
        self.assertEqual((await client.post("/oauth/register", data="no json")).status_code, 400)

    async def test_registration_gives_a_public_client(self):
        data = (
            await self.client_for(self.app).post("/oauth/register", json={"client_name": "  Claude\n  Desktop ", "redirect_uris": [REDIRECT]})
        ).get_json()
        self.assertTrue(data["client_id"].startswith("msc_"))
        self.assertEqual(data["client_name"], "Claude Desktop")
        self.assertNotIn("client_secret", data)

    async def test_the_number_of_clients_is_limited(self):
        with mock.patch.object(oauth, "MAX_CLIENTS", 2):
            first, second, third = await self.register(), await self.register(), await self.register()
            self.assertEqual([bool(await oauth.get_client(app)) for app in (first, second, third)], [False, True, True])

    async def test_a_full_registry_makes_room_by_dropping_unused_clients_but_never_used_ones(self):
        with mock.patch.object(oauth, "MAX_CLIENTS", 2):
            _, used = await self.grant()
            unused = await self.register()
            with closing(db()) as conn, conn:
                conn.execute(
                    "UPDATE oauth_clients SET created_at = ? WHERE client_id = ?", ((oauth._now() - timedelta(minutes=20)).isoformat(), unused)
                )
            await self.register()  # er is plek gemaakt
            self.assertIsNone(await oauth.get_client(unused))
            self.assertIsNotNone(await oauth.get_client(used))
            await self.grant()  # nu hebben beide apps toestemming: er is geen plek te maken
            self.assertEqual((await self.client_for(self.app).post("/oauth/register", json={"redirect_uris": [REDIRECT]})).status_code, 503)

    async def test_stale_unused_clients_are_cleaned_up(self):
        client_id = await self.register()
        with closing(db()) as conn, conn:
            conn.execute("UPDATE oauth_clients SET created_at = ?", ((oauth._now() - timedelta(days=2)).isoformat(),))
        await self.register()
        self.assertIsNone(await oauth.get_client(client_id))


class AuthorizeTest(McpTestCase):
    async def test_not_logged_in_goes_to_the_login_and_back(self):
        client_id = await self.register()
        _, challenge = pkce()
        response = await self.client_for(self.app).get(
            "/oauth/authorize",
            query_string={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers["Location"])
        self.assertEqual(location.path, "/")
        back = parse_qs(location.query)["next"][0]
        self.assertTrue(back.startswith("/oauth/authorize?"))
        self.assertIn(client_id, back)

    async def test_consent_page_names_the_app_and_the_user(self):
        client_id = await self.register(name="Mijn <b>AI</b>")
        _, challenge = pkce()
        page = await self.admin.get(
            "/oauth/authorize",
            query_string={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        html = page.get_data(as_text=True)
        self.assertIn("Mijn &lt;b&gt;AI&lt;/b&gt;", html)
        self.assertNotIn("<b>AI</b>", html)
        self.assertIn("admin", html)
        self.assertIn("kan niets verwijderen", html)
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        self.assertEqual(page.headers["X-Frame-Options"], "DENY")

    async def test_bad_client_or_redirect_never_redirects(self):
        client_id = await self.register()
        _, challenge = pkce()
        base = {"response_type": "code", "code_challenge": challenge, "code_challenge_method": "S256"}
        for params in (
            {**base, "client_id": "unknown", "redirect_uri": REDIRECT},
            {**base, "client_id": client_id, "redirect_uri": "https://evil.example.com/cb"},
        ):
            response = await self.admin.get("/oauth/authorize", query_string=params)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn("Location", response.headers)

    async def test_protocol_errors_go_back_to_the_app(self):
        client_id = await self.register()
        _, challenge = pkce()
        good = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s1",
        }
        cases = [
            ({"response_type": "token"}, "unsupported_response_type"),
            ({"code_challenge_method": "plain"}, "invalid_request"),
            ({"code_challenge": ""}, "invalid_request"),
            ({"resource": "https://other.example.com/mcp"}, "invalid_target"),
            ({"scope": "admin"}, "invalid_scope"),
        ]
        for change, error in cases:
            response = await self.admin.get("/oauth/authorize", query_string={**good, **change})
            self.assertEqual(response.status_code, 302, change)
            query = parse_qs(urlsplit(response.headers["Location"]).query)
            self.assertEqual((query["error"], query["state"]), ([error], ["s1"]), change)

    async def test_deny_and_allow(self):
        client_id = await self.register()
        _, challenge = pkce()
        signed = await self.authorize(self.admin, client_id, challenge)
        denied = await self.admin.post("/oauth/authorize", data={"request": signed, "decision": "deny"})
        self.assertEqual(parse_qs(urlsplit(denied.headers["Location"]).query)["error"], ["access_denied"])
        allowed = await self.admin.post("/oauth/authorize", data={"request": signed, "decision": "allow"})
        self.assertIn("code", parse_qs(urlsplit(allowed.headers["Location"]).query))

    async def test_the_decision_is_protected_against_forgery(self):
        client_id = await self.register()
        _, challenge = pkce()
        signed = await self.authorize(self.admin, client_id, challenge)
        post = lambda client, **kw: client.post(
            "/oauth/authorize", data={"request": kw.get("request", signed), "decision": "allow"}, headers=kw.get("headers", {})
        )
        self.assertEqual((await post(self.admin, request=signed + "x")).status_code, 400)  # aangepaste ondertekening
        self.assertEqual((await post(self.admin, headers={"Origin": "https://evil.example.com"})).status_code, 403)
        self.assertEqual((await post(self.client_for(self.app))).status_code, 401)  # niet ingelogd
        self.assertEqual((await post(self.admin, headers={"Origin": BASE})).status_code, 302)

    async def test_the_consent_belongs_to_the_user_who_saw_it(self):
        anna = await self.join()
        client_id = await self.register()
        _, challenge = pkce()
        signed = await self.authorize(anna, client_id, challenge)
        stolen = await self.admin.post("/oauth/authorize", data={"request": signed, "decision": "allow"})
        self.assertEqual(stolen.status_code, 403)

    async def test_loopback_redirect_may_pick_its_own_port(self):
        client_id = await self.register(("http://localhost:33418/callback",))
        _, challenge = pkce()
        page = await self.admin.get(
            "/oauth/authorize",
            query_string={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "http://localhost:51234/callback",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        self.assertEqual(page.status_code, 200)
        other_path = await self.admin.get(
            "/oauth/authorize",
            query_string={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "http://localhost:51234/other",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        self.assertEqual(other_path.status_code, 400)


class TokenTest(McpTestCase):
    async def exchange(self, client_id, code, verifier, **extra):
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
            **extra,
        }
        return await self.client_for(self.app).post("/oauth/token", data=form)

    async def code(self, user=None, client_id=None):
        client_id = client_id or await self.register()
        verifier, challenge = pkce()
        signed = await self.authorize(user or self.admin, client_id, challenge)
        done = await (user or self.admin).post("/oauth/authorize", data={"request": signed, "decision": "allow"})
        return client_id, verifier, parse_qs(urlsplit(done.headers["Location"]).query)["code"][0]

    async def test_full_flow_returns_bearer_tokens(self):
        tokens, _ = await self.grant()
        self.assertEqual((tokens["token_type"], tokens["expires_in"], tokens["scope"]), ("Bearer", 3600, "mealieshopper"))
        self.assertTrue(tokens["access_token"].startswith("msa_") and tokens["refresh_token"].startswith("msr_"))
        with closing(db()) as conn:
            stored = json.dumps(
                [dict(r) for r in conn.execute("SELECT * FROM oauth_tokens")] + [dict(r) for r in conn.execute("SELECT * FROM oauth_codes")]
            )
        self.assertNotIn(tokens["access_token"], stored)
        self.assertNotIn(tokens["refresh_token"], stored)

    async def test_token_endpoint_accepts_json_too(self):
        client_id, verifier, code = await self.code()
        response = await self.client_for(self.app).post(
            "/oauth/token",
            json={"grant_type": "authorization_code", "code": code, "client_id": client_id, "redirect_uri": REDIRECT, "code_verifier": verifier},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_wrong_pkce_verifier_fails(self):
        client_id, _, code = await self.code()
        response = await self.exchange(client_id, code, pkce()[0])
        self.assertEqual((response.status_code, response.get_json()["error"]), (400, "invalid_grant"))

    async def test_code_checks(self):
        client_id, verifier, code = await self.code()
        other = await self.register(name="Andere")
        self.assertEqual((await self.exchange(other, code, verifier)).status_code, 400)  # andere app
        self.assertEqual((await self.exchange(client_id, code, verifier, redirect_uri="https://claude.ai/other")).status_code, 400)
        self.assertEqual((await self.exchange(client_id, code, verifier, resource="https://other.example.com/mcp")).status_code, 400)
        self.assertEqual((await self.exchange(client_id, "nonsense", verifier)).status_code, 400)
        self.assertEqual((await self.exchange(client_id, code, "kort")).status_code, 400)
        self.assertEqual((await self.exchange(client_id, code, verifier)).status_code, 200)

    async def test_a_code_works_once_and_reuse_revokes_the_tokens(self):
        client_id, verifier, code = await self.code()
        first = (await self.exchange(client_id, code, verifier)).get_json()
        self.assertEqual((await self.rpc(first["access_token"], "ping")).status_code, 200)
        self.assertEqual((await self.exchange(client_id, code, verifier)).status_code, 400)
        self.assertEqual((await self.rpc(first["access_token"], "ping")).status_code, 401)

    async def test_expired_code(self):
        client_id, verifier, code = await self.code()
        with closing(db()) as conn, conn:
            conn.execute("UPDATE oauth_codes SET expires_at = ?", ((oauth._now() - timedelta(seconds=1)).isoformat(),))
        self.assertEqual((await self.exchange(client_id, code, verifier)).status_code, 400)

    async def test_unknown_grant_type(self):
        response = await self.client_for(self.app).post("/oauth/token", data={"grant_type": "password"})
        self.assertEqual(response.get_json()["error"], "unsupported_grant_type")

    async def test_refresh_rotates_and_a_replay_revokes_everything(self):
        tokens, client_id = await self.grant()
        refresh = lambda token, cid=client_id: self.client_for(self.app).post(
            "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": cid}
        )
        second = await refresh(tokens["refresh_token"])
        self.assertEqual(second.status_code, 200)
        new = second.get_json()
        self.assertNotEqual(new["access_token"], tokens["access_token"])
        self.assertEqual((await self.rpc(new["access_token"], "ping")).status_code, 200)
        replay = await refresh(tokens["refresh_token"])  # het oude token is al gebruikt
        self.assertEqual(replay.status_code, 400)
        self.assertEqual((await self.rpc(new["access_token"], "ping")).status_code, 401)  # de hele reeks is ingetrokken
        self.assertEqual((await refresh(new["refresh_token"])).status_code, 400)
        self.assertEqual((await refresh("msr_nope")).status_code, 400)

    async def test_refresh_needs_the_same_client(self):
        tokens, _ = await self.grant()
        response = await self.client_for(self.app).post(
            "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": await self.register(name="x")}
        )
        self.assertEqual(response.status_code, 400)

    async def test_revoke(self):
        tokens, _ = await self.grant()
        client = self.client_for(self.app)
        self.assertEqual((await client.post("/oauth/revoke", data={"token": "unknown"})).status_code, 200)
        self.assertEqual((await client.post("/oauth/revoke", data={"token": tokens["refresh_token"]})).status_code, 200)
        self.assertEqual((await self.rpc(tokens["access_token"], "ping")).status_code, 401)

    async def test_expired_access_token(self):
        tokens, _ = await self.grant()
        with closing(db()) as conn, conn:
            conn.execute("UPDATE oauth_tokens SET access_expires = ?", ((oauth._now() - timedelta(seconds=1)).isoformat(),))
        self.assertEqual((await self.rpc(tokens["access_token"], "ping")).status_code, 401)


class UserBindingTest(McpTestCase):
    async def test_a_token_acts_for_the_user_who_gave_consent(self):
        anna = await self.join()
        tokens, _ = await self.grant(anna)
        self.assertEqual((await oauth.verify_access_token(tokens["access_token"], MCP_URL))["username"], "anna")
        mine = (await anna.get("/api/mcp/status")).get_json()["apps"]
        self.assertEqual([a["name"] for a in mine], ["Claude"])
        self.assertEqual((await self.admin.get("/api/mcp/status")).get_json()["apps"], [])  # de beheerder ziet de apps van Anna niet

    async def test_users_cannot_revoke_each_others_apps(self):
        anna = await self.join()
        _, client_id = await self.grant(anna)
        self.assertEqual((await self.admin.delete(f"/api/mcp/apps/{client_id}")).status_code, 404)
        self.assertEqual((await anna.delete(f"/api/mcp/apps/{client_id}")).status_code, 200)
        self.assertEqual((await anna.get("/api/mcp/status")).get_json()["apps"], [])

    async def test_revoking_cuts_off_the_token(self):
        tokens, client_id = await self.grant()
        self.assertEqual((await self.rpc(tokens["access_token"], "ping")).status_code, 200)
        self.assertEqual((await self.admin.delete(f"/api/mcp/apps/{client_id}")).status_code, 200)
        self.assertEqual((await self.rpc(tokens["access_token"], "ping")).status_code, 401)

    async def test_a_new_password_cuts_off_that_users_apps_only(self):
        anna = await self.join()
        anna_tokens, _ = await self.grant(anna)
        admin_tokens, _ = await self.grant(self.admin)
        await anna.post("/api/auth/password", json={"password": "nieuw-wachtwoord-123", "currentPassword": ANNA})
        self.assertEqual((await self.rpc(anna_tokens["access_token"], "ping")).status_code, 401)
        self.assertEqual((await self.rpc(admin_tokens["access_token"], "ping")).status_code, 200)
        refresh = await self.client_for(self.app).post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": anna_tokens["refresh_token"], "client_id": await self.register(name="x")},
        )
        self.assertEqual(refresh.status_code, 400)

    async def test_deleting_the_user_removes_their_apps(self):
        anna = await self.join()
        tokens, _ = await self.grant(anna)
        anna_id = (await anna.get("/api/auth/status")).get_json()["userId"]
        await self.admin.delete(f"/api/users/{anna_id}")
        self.assertEqual((await self.rpc(tokens["access_token"], "ping")).status_code, 401)
        with closing(db()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM oauth_tokens").fetchone()[0], 0)

    async def test_status_requires_a_session(self):
        self.assertEqual((await self.client_for(self.app).get("/api/mcp/status")).status_code, 401)
        self.assertEqual((await self.client_for(self.app).delete("/api/mcp/apps/x")).status_code, 401)
        status = (await self.admin.get("/api/mcp/status")).get_json()
        self.assertEqual((status["enabled"], status["url"]), (True, MCP_URL))
        self.assertIn("import_recipe_to_mealie", [t["name"] for t in status["tools"]])

    async def test_a_session_cookie_is_not_a_token_and_a_token_is_not_a_session(self):
        tokens, _ = await self.grant()
        client = self.client_for(self.app)
        self.assertEqual((await client.get("/api/ah/lists", headers={"Authorization": f"Bearer {tokens['access_token']}"})).status_code, 401)
        cookie = self.admin.get_cookie(auth.SESSION_COOKIE_NAME).value
        self.assertEqual(
            (
                await self.client_for(self.app).post(
                    "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": f"Bearer {cookie}"}
                )
            ).status_code,
            401,
        )


class LoginReturnTest(McpTestCase):
    def test_the_app_sends_you_back_to_the_consent_page_after_logging_in(self):
        # De server stuurt naar /?next=...; het script van de pagina moet na het inloggen terugkeren,
        # maar alleen naar de toestemmingspagina (geen open redirect).
        source = (Path(__file__).resolve().parent.parent / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function continueAfterLogin", source)
        self.assertIn(r"/^\/oauth\/authorize\?/.test(next)", source)
        self.assertIn("window.location.replace(next)", source)
        self.assertLess(source.index("if (continueAfterLogin())"), source.index("const credentials = loadCredentials();"))


class SettingsEffectTest(McpTestCase):
    async def test_changing_the_public_address_makes_apps_ask_permission_again(self):
        tokens, _ = await self.grant()
        self.assertEqual((await self.rpc(tokens["access_token"], "ping")).status_code, 200)
        self.assertEqual((await self.admin.put("/api/server-settings", json={"publicBaseUrl": "https://shop.example.com"})).status_code, 200)
        # Het token is uitgegeven voor het oude adres van de MCP-server.
        response = await self.client_for(self.app).post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            base_url="https://shop.example.com",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        self.assertEqual(response.status_code, 401)

    async def test_a_token_stops_answering_while_the_server_is_switched_off_and_works_again_after(self):
        tokens, _ = await self.grant()
        await self.admin.put("/api/server-settings", json={"mcpEnabled": False})
        self.assertEqual((await self.rpc(tokens["access_token"], "ping")).status_code, 404)
        await self.admin.put("/api/server-settings", json={"mcpEnabled": True})
        self.assertEqual((await self.rpc(tokens["access_token"], "ping")).status_code, 200)


class ProtocolTest(McpTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.token = (await self.grant())[0]["access_token"]

    async def test_unauthorized_points_to_the_metadata(self):
        for headers in ({}, {"Authorization": "Bearer msa_wrong"}, {"Authorization": "Basic abc"}):
            response = await self.client_for(self.app).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers)
            self.assertEqual(response.status_code, 401)
            challenge = response.headers["WWW-Authenticate"]
            self.assertIn(f'resource_metadata="{BASE}/.well-known/oauth-protected-resource"', challenge)
        self.assertIn(
            "invalid_token",
            (await self.client_for(self.app).post("/mcp", json={}, headers={"Authorization": "Bearer msa_wrong"})).headers["WWW-Authenticate"],
        )

    async def test_initialize_negotiates_the_version(self):
        for asked, expected in (
            ("2025-03-26", "2025-03-26"),
            ("2025-06-18", "2025-06-18"),
            ("1999-01-01", mcp.LATEST_PROTOCOL),
            (None, mcp.LATEST_PROTOCOL),
        ):
            result = (
                await self.rpc(self.token, "initialize", {"protocolVersion": asked, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
            ).get_json()["result"]
            self.assertEqual(result["protocolVersion"], expected)
            self.assertEqual(result["serverInfo"]["name"], "mealieshopper")
            self.assertIn("tools", result["capabilities"])
            self.assertIn("AH-mandje vullen kan niet", result["instructions"])

    async def test_notifications_get_no_body(self):
        response = await self.rpc(self.token, "notifications/initialized", request_id=None)
        self.assertEqual((response.status_code, response.get_data()), (202, b""))

    async def test_batches(self):
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        replies = (await self.client_for(self.app).post("/mcp", json=batch, headers={"Authorization": f"Bearer {self.token}"})).get_json()
        self.assertEqual([r["id"] for r in replies], [1, 2])

    async def test_errors(self):
        auth_header = {"Authorization": f"Bearer {self.token}"}
        client = self.client_for(self.app)
        self.assertEqual((await client.post("/mcp", data="{kapot", headers=auth_header)).get_json()["error"]["code"], -32700)
        self.assertEqual(
            (await client.post("/mcp", json={"jsonrpc": "1.0", "id": 1, "method": "ping"}, headers=auth_header)).get_json()["error"]["code"], -32600
        )
        self.assertEqual((await self.rpc(self.token, "bogus/method")).get_json()["error"]["code"], -32601)
        self.assertEqual((await self.rpc(self.token, "tools/call", {"name": "nope"})).get_json()["error"]["code"], -32602)
        self.assertEqual((await self.rpc(self.token, "tools/list", [1])).get_json()["error"]["code"], -32602)
        self.assertEqual(
            (
                await client.post(
                    "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={**auth_header, "Mcp-Protocol-Version": "1999-01-01"}
                )
            ).status_code,
            400,
        )
        self.assertEqual((await client.post("/mcp", data="x" * 2_000_000, headers=auth_header)).status_code, 413)

    async def test_no_streams_and_no_sessions(self):
        for method in ("get", "delete"):
            response = await getattr(self.client_for(self.app), method)("/mcp", headers={"Authorization": f"Bearer {self.token}"})
            self.assertEqual(response.status_code, 405)
            self.assertEqual(response.headers["Allow"], "POST")

    async def test_tools_list_has_schemas_and_honest_annotations(self):
        tools = {t["name"]: t for t in (await self.rpc(self.token, "tools/list")).get_json()["result"]["tools"]}
        self.assertEqual(
            set(tools),
            {
                "get_week_menu",
                "search_mealie_recipes",
                "plan_meal",
                "remove_planned_meal",
                "search_allerhande_recipes",
                "list_saved_ah_recipes",
                "list_ah_recipe_groups",
                "list_ah_lists",
                "get_ah_list",
                "search_ah_list_items",
                "search_ah_products",
                "import_recipe_to_mealie",
                "get_ah_basket",
                "list_ah_orders",
                "get_ah_order",
                "list_ah_receipts",
                "get_ah_receipt",
                "search_ah_purchases",
                "search_picnic_products",
                "get_picnic_basket",
                "list_picnic_deliveries",
                "get_picnic_delivery",
                "list_picnic_orders",
                "get_picnic_order",
                "list_picnic_delivery_slots",
                "list_picnic_recipes",
                "list_picnic_favorites",
                "list_crisp_recipes",
                "search_jumbo_products",
                "get_jumbo_basket",
                "get_jumbo_list",
                "list_jumbo_lists",
                "list_jumbo_orders",
                "get_jumbo_order",
                "list_jumbo_open_orders",
                "search_jumbo_recipes",
                "list_jumbo_recipe_lists",
                "get_jumbo_recipe_list",
                "get_jumbo_recipe",
                "review_offer_matches",
                "report_offer_mismatch",
                "list_offer_mismatches",
                "get_price_history",
            },
        )
        # De enige tool die iets weghaalt, haalt een maaltijd uit het weekmenu (het recept blijft); die zegt dat eerlijk.
        destructive = {"remove_planned_meal"}
        for name, tool in tools.items():
            self.assertEqual(tool["inputSchema"]["type"], "object", name)
            self.assertFalse(tool["inputSchema"]["additionalProperties"], name)
            self.assertTrue(tool["description"], name)
            self.assertIs(tool["annotations"]["destructiveHint"], name in destructive, name)
        self.assertEqual(
            [n for n, t in tools.items() if not t["annotations"]["readOnlyHint"]],
            ["plan_meal", "remove_planned_meal", "report_offer_mismatch", "import_recipe_to_mealie"],
        )
        self.assertIs(tools["report_offer_mismatch"]["annotations"]["idempotentHint"], True, "dezelfde melding twee keer is dezelfde melding")
        self.assertIs(tools["plan_meal"]["annotations"]["idempotentHint"], False, "twee keer plannen geeft twee maaltijden")
        # Geen enkele tool vult het mandje of verwijdert iets bij een winkel.
        # De tools die over het mandje of bestellingen gaan, lezen alleen; er is geen tool die daar iets toevoegt, wijzigt of verwijdert.
        for name, tool in tools.items():
            if any(word in name for word in ("cart", "basket", "order", "receipt", "delete", "remove", "clear")) and name not in destructive:
                self.assertTrue(name.startswith(("get_", "list_", "search_")), name)
                self.assertTrue(tool["annotations"]["readOnlyHint"], name)
        self.assertFalse(
            any(name.startswith(("add_", "fill_", "place_", "delete_", "remove_", "clear_", "update_")) for name in set(tools) - destructive)
        )


class OfferReviewToolsTest(McpTestCase):
    """ChatGPT en Claude beoordelen de koppelingen tussen ingrediënten en aanbiedingen, en melden de foute."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.token = (await self.grant())[0]["access_token"]
        from mealieshopper import offers

        self.offers = offers
        fetched = [
            {"id": "1", "title": "AH Kipfilet", "price": 3.0, "priceBefore": 4.0, "promoLabel": "Bonus"},
            {"id": "2", "title": "Jumbo Kipfilet", "price": 3.5, "priceBefore": 4.0, "promoLabel": "Bonus"},
            {"id": "3", "title": "AH Tomaten rond", "price": 1.0, "priceBefore": 2.0, "promoLabel": "Bonus"},
        ]
        recipes = [
            {"id": "r1", "title": "Kip met tomaat", "image": "", "url": "", "ingredients": ["400 g kipfilet", "4 tomaten"]},
            {"id": "r2", "title": "Kipsalade", "image": "", "url": "", "ingredients": ["kipfilet", "tomaten"]},
        ]
        with mock.patch.dict(offers.FETCHERS, {"ah": lambda: returned(fetched)}):
            await offers.sync("ah")
        with mock.patch.object(offers, "COLLECTORS", (("mealie", lambda: returned(recipes)),)):
            await offers.sync_recipes()

    async def data(self, name, args=None):
        result = await self.call(self.token, name, args)
        self.assertFalse(result["isError"], result["content"][0]["text"])
        return json.loads(result["content"][0]["text"])

    async def test_review_lists_each_pair_once_with_the_number_of_recipes(self):
        data = await self.data("review_offer_matches", {"store": "ah"})
        self.assertEqual(data["total"], 2, "kipfilet en tomaten: twee paren, ook al staan ze in twee recepten")
        pair = data["pairs"][0]
        self.assertEqual((pair["offerId"], pair["product"], pair["recipes"]), ("1", "AH Kipfilet", 2))
        self.assertEqual(sorted(pair["exampleRecipes"]), ["Kip met tomaat", "Kipsalade"])
        self.assertIn("report_offer_mismatch", data["hint"])
        self.assertEqual((await self.data("review_offer_matches", {"store": "ah", "limit": 1, "offset": 1}))["pairs"][0]["offerId"], "3")

    async def test_a_reported_pair_leaves_the_review_and_can_be_listed_and_undone(self):
        reported = await self.data(
            "report_offer_mismatch", {"store": "ah", "ingredient": "400 g kipfilet", "offer_id": "1", "reason": "  geen\nkip "}
        )
        self.assertTrue(reported["reported"])
        pairs = {p["offerId"] for p in (await self.data("review_offer_matches", {"store": "ah"}))["pairs"]}
        self.assertEqual(pairs, {"2", "3"}, "het andere kipfilet-product neemt de plaats in")
        listed = await self.data("list_offer_mismatches")
        self.assertEqual(
            (listed["total"], listed["reports"][0]["offerId"], listed["reports"][0]["source"], listed["reports"][0]["reason"]),
            (1, "1", "assistant", "geen kip"),
        )
        self.assertTrue(
            (await self.data("report_offer_mismatch", {"store": "ah", "ingredient": "400 g kipfilet", "offer_id": "1", "undo": True}))["undone"]
        )
        self.assertEqual((await self.data("list_offer_mismatches", {"store": "ah"}))["total"], 0)
        self.assertEqual((await self.data("review_offer_matches", {"store": "ah"}))["total"], 2)

    async def test_bad_input_is_a_readable_error(self):
        for name, args in (
            ("review_offer_matches", {"store": "nope"}),
            ("report_offer_mismatch", {"store": "ah", "ingredient": "kipfilet"}),
            ("report_offer_mismatch", {"store": "ah", "ingredient": "kipfilet", "offer_id": "999"}),
        ):
            self.assertTrue((await self.call(self.token, name, args))["isError"], name)

    async def test_the_app_flag_and_the_assistant_share_the_same_reports(self):
        await self.offers.report_mismatch("ah", "tomaten", "3")
        listed = await self.data("list_offer_mismatches")
        self.assertEqual([(r["product"], r["source"]) for r in listed["reports"]], [("AH Tomaten rond", "app")])


class PurchaseToolsTest(McpTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.token = (await self.grant())[0]["access_token"]

    async def data(self, name, args=None):
        result = await self.call(self.token, name, args)
        self.assertFalse(result["isError"], result["content"][0]["text"])
        return json.loads(result["content"][0]["text"])

    async def seed(self):
        from mealieshopper import ah_orders

        await ah_orders.save_basket(
            {"id": 9, "state": "OPEN", "total": 4.5, "items": [{"productId": 1, "title": "Koffiebonen", "quantity": 2, "amount": 4.5}]}
        )
        with (
            mock.patch.object(
                ah, "get_open_fulfillments", return_value=[{"id": 5, "state": "SCHEDULED", "total": 20.0, "deliveryDate": "2026-10-20"}]
            ),
            mock.patch.object(ah, "get_closed_fulfillments", return_value=[]),
            mock.patch.object(
                ah,
                "get_order_details",
                return_value={
                    "id": 5,
                    "state": "DELIVERED",
                    "deliveryDate": "2026-10-20",
                    "items": [{"productId": 1, "title": "Koffiebonen", "brand": "AH", "quantity": 1, "amount": 5.0, "taxonomy": "Koffie"}],
                },
            ),
            mock.patch.object(image_cache, "prefetch_async", new_callable=mock.AsyncMock),
        ):  # geen task die echt foto's ophaalt
            await ah_orders.sync_orders()
        with (
            mock.patch.object(ah, "get_receipts", return_value=[{"id": "R1", "dateTime": "2026-10-01T10:00:00", "total": 5.0}]),
            mock.patch.object(
                ah,
                "get_receipt",
                return_value={
                    "id": "R1",
                    "items": [{"productId": 1, "name": "Koffiebonen", "quantity": 1, "price": 5.0, "amount": 5.0}],
                    "discounts": [],
                    "payments": [{"method": "PIN", "amount": 5.0}],
                },
            ),
            mock.patch.object(ah, "search_hq_ids", return_value=[]),
            mock.patch.object(image_cache, "prefetch_async", new_callable=mock.AsyncMock),
        ):
            await ah_orders.sync_receipts()

    async def test_empty_copy_says_so(self):
        basket = await self.data("get_ah_basket")
        self.assertEqual((basket["itemCount"], basket["syncedAt"]), (0, None))
        self.assertIn("Nog niet gesynchroniseerd", basket["note"])
        self.assertIn("Nog niet gesynchroniseerd", (await self.data("list_ah_orders"))["note"])

    async def test_tools_read_the_local_copy_and_never_ask_ah(self):
        await self.seed()
        with (
            mock.patch.object(ah, "_get_json", side_effect=AssertionError("AH")),
            mock.patch.object(ah, "_graphql", side_effect=AssertionError("AH")),
        ):
            basket = await self.data("get_ah_basket")
            orders = await self.data("list_ah_orders")
            order = await self.data("get_ah_order", {"order_id": 5})
            receipts = await self.data("list_ah_receipts")
            receipt = await self.data("get_ah_receipt", {"receipt_id": "R1"})
            found = await self.data("search_ah_purchases", {"query": "koffie"})
        self.assertIn("boodschappenlijst", basket["note"])
        self.assertEqual((basket["units"], basket["total"]), (2, 4.5))
        self.assertEqual((orders["total"], orders["orders"][0]["id"], orders["orders"][0]["itemCount"]), (1, 5, 1))
        self.assertEqual((order["items"][0]["title"], order["items"][0]["taxonomy"]), ("Koffiebonen", "Koffie"))
        self.assertEqual((receipts["receipts"][0]["id"], receipt["payments"][0]["method"]), ("R1", "PIN"))
        self.assertEqual((found["total"], found["products"][0]["product"]), (2, "Koffiebonen"))

    async def test_unknown_ids_and_bad_input_are_tool_errors(self):
        await self.seed()
        for name, args in (
            ("get_ah_order", {"order_id": 999}),
            ("get_ah_order", {"order_id": "x"}),
            ("get_ah_order", {}),
            ("get_ah_receipt", {"receipt_id": "nope"}),
            ("search_ah_purchases", {"query": " "}),
        ):
            self.assertTrue((await self.call(self.token, name, args))["isError"], (name, args))

    async def test_limits(self):
        await self.seed()
        self.assertEqual(len((await self.data("list_ah_orders", {"limit": 1}))["orders"]), 1)
        self.assertEqual(len((await self.data("search_ah_purchases", {"query": "koffie", "limit": 1}))["occurrences"]), 1)


class ToolsTest(McpTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.token = (await self.grant())[0]["access_token"]

    def text(self, result):
        return result["content"][0]["text"]

    async def data(self, name, args=None):
        result = await self.call(self.token, name, args)
        self.assertFalse(result["isError"], self.text(result))
        return json.loads(self.text(result))

    async def test_picnic_recipes_tool(self):
        recipes = [{"id": f"r{n}", "name": f"Recept {n}", "image": "https://x/y.png", "minutes": 20, "tags": [], "segment": None} for n in range(5)]
        with (
            mock.patch.object(picnic, "configured_auth_key", return_value="key"),
            mock.patch.object(picnic_recipes, "get_recipes", new_callable=mock.AsyncMock, return_value=recipes) as get,
        ):
            default = await self.data("list_picnic_recipes")
            cookbook = await self.data("list_picnic_recipes", {"source": "cookbook", "limit": 2})
        self.assertEqual((default["source"], default["total"], len(default["recipes"])), ("saved", 5, 5))
        self.assertEqual((cookbook["source"], cookbook["total"], len(cookbook["recipes"])), ("cookbook", 5, 2))
        self.assertEqual([c.args for c in get.call_args_list], [("saved",), ("cookbook",)])
        self.assertEqual(set(default["recipes"][0]), {"id", "name", "minutes", "tags"})  # geen afbeeldingsadressen

    async def test_crisp_recipes_tool(self):
        recipes = [
            {"id": str(n), "name": f"Recept {n}", "image": "https://crispapp.nl/blob/x?thumb=512", "minutes": 20, "portions": 2, "tags": []}
            for n in range(5)
        ]
        with (
            mock.patch.object(crisp, "configured_client_id", return_value="apparaat-id"),
            mock.patch.object(crisp, "get_saved_recipes", return_value={"recipes": recipes, "total": 5}),
        ):
            default = await self.data("list_crisp_recipes")
            two = await self.data("list_crisp_recipes", {"limit": 2})
        self.assertEqual((default["source"], default["total"], len(default["recipes"])), ("saved", 5, 5))
        self.assertEqual((two["total"], len(two["recipes"])), (5, 2))
        self.assertEqual(set(default["recipes"][0]), {"id", "name", "minutes", "portions", "tags"})  # geen afbeeldingsadressen
        with (
            mock.patch.object(crisp, "configured_client_id", return_value=""),
            mock.patch.object(crisp, "get_saved_recipes", side_effect=AssertionError("niet ophalen")),
        ):
            self.assertTrue((await self.call(self.token, "list_crisp_recipes"))["isError"])

    async def test_picnic_delivery_tool(self):
        found = {
            "id": "d1",
            "status": "COMPLETED",
            "total": 15.0,
            "itemCount": 3,
            "items": [{"id": "s1", "title": "Melk", "unitSize": "1 l", "quantity": 2, "price": 2.58, "image": "https://x/y.png", "listPrice": None}],
        }
        with (
            mock.patch.object(picnic, "configured_auth_key", return_value="key"),
            mock.patch.object(picnic, "get_delivery", return_value=found) as get,
        ):
            data = await self.data("get_picnic_delivery", {"id": "d1"})
        self.assertEqual(get.call_args.args, ("d1",))
        self.assertEqual((data["id"], data["itemCount"]), ("d1", 3))
        self.assertEqual(data["items"], [{"title": "Melk", "size": "1 l", "quantity": 2, "price": 2.58}])
        with (
            mock.patch.object(picnic, "configured_auth_key", return_value="key"),
            mock.patch.object(picnic, "get_delivery", side_effect=ValueError("Ongeldige bestelling")),
        ):
            self.assertTrue((await self.call(self.token, "get_picnic_delivery", {"id": "x"}))["isError"])

    async def test_picnic_favorites_tool(self):
        products = [
            {"id": f"s{n}", "title": f"Product {n}", "unitSize": "1 l", "price": 1.5, "isBonus": n == 0, "image": "https://x/y.png", "maxCount": 5}
            for n in range(4)
        ]
        with (
            mock.patch.object(picnic, "configured_auth_key", return_value="key"),
            mock.patch.object(picnic, "get_favorites", return_value={"products": products, "total": 40, "filtered": True}),
        ):
            data = await self.data("list_picnic_favorites", {"limit": 2})
            self.assertEqual((data["total"], len(data["products"]), data["onlyFavorites"]), (4, 2, True))
            self.assertEqual(set(data["products"][0]), {"title", "size", "price", "promotion"})
        with mock.patch.object(picnic, "configured_auth_key", return_value=""):
            self.assertTrue((await self.call(self.token, "list_picnic_favorites"))["isError"])

    async def test_picnic_recipes_tool_refuses_unknown_sources_and_an_unlinked_account(self):
        with (
            mock.patch.object(picnic, "configured_auth_key", return_value="key"),
            mock.patch.object(picnic_recipes, "get_recipes", new_callable=mock.AsyncMock, side_effect=AssertionError("niet ophalen")),
        ):
            self.assertTrue((await self.call(self.token, "list_picnic_recipes", {"source": "boodschappen"}))["isError"])
        with mock.patch.object(picnic, "configured_auth_key", return_value=""):
            self.assertTrue((await self.call(self.token, "list_picnic_recipes"))["isError"])

    async def test_week_menu(self):
        entries = [
            {
                "id": 5,
                "date": "2026-10-20",
                "entryType": "dinner",
                "recipe": {"name": "Pasta", "slug": "pasta"},
                "recipeDetail": {"recipeIngredient": [{"display": "400 g  spaghetti"}, {"note": "peper"}, {}]},
                "servings": {"scale": 2.0, "base": 2, "planned": 4},
                "kcal": {"perServing": 490, "total": 1960},
                "nutrition": [{"key": "calories", "quantity": 490, "unit": "kcal"}, {"key": "sodiumContent", "quantity": 200, "unit": "mg"}],
                "nutritionTotal": [{"key": "calories", "quantity": 1960, "unit": "kcal"}, {"key": "sodiumContent", "quantity": 800, "unit": "mg"}],
            },
            {"id": 4, "date": "2026-10-19", "entryType": "dinner", "title": "Restjes", "text": "Van  zondag", "recipe": None, "recipeDetail": None},
        ]
        with (
            mock.patch.object(mealie, "get_meal_plan_with_recipes", new_callable=mock.AsyncMock, return_value=entries) as plan,
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://mealie.example"),
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="home"),
        ):
            data = await self.data("get_week_menu", {"start_date": "2026-10-19", "days": 3})
        plan.assert_called_once_with("2026-10-19", "2026-10-21")
        self.assertEqual([m["date"] for m in data["meals"]], ["2026-10-19", "2026-10-20"])
        self.assertEqual(data["meals"][0]["recipe"], "Restjes")
        self.assertEqual(data["meals"][1]["url"], "https://mealie.example/g/home/r/pasta")
        self.assertEqual(data["meals"][1]["ingredients"], ["400 g spaghetti", "peper"])
        # De porties uit de planner van Mealie (issue #159); een notitie heeft er geen.
        self.assertEqual([m["servings"] for m in data["meals"]], [None, 4])
        # De calorieën per persoon en voor de porties samen (issue #283).
        pasta = next(m for m in data["meals"] if m["id"] == 5)
        self.assertEqual((pasta["kcalPerServing"], pasta["kcalTotal"]), (490, 1960))
        self.assertEqual((pasta["nutritionPerServing"]["saltG"], pasta["nutritionTotal"]["saltG"], pasta["nutritionTotal"]["kcal"]), (0.5, 2.0, 1960))
        self.assertIsNone(next(m for m in data["meals"] if m["id"] == 4)["nutritionPerServing"], "een notitie heeft er geen")
        self.assertEqual(
            data["days"], [{"date": "2026-10-20", "mealsWithoutNutrition": 0, "perPerson": pasta["nutritionPerServing"]}], "een notitie telt niet mee"
        )
        # Het id is nodig om een maaltijd met remove_planned_meal weg te halen.
        self.assertEqual([(m["id"], m["note"]) for m in data["meals"]], [(4, "Van zondag"), (5, None)])

    async def test_week_menu_has_a_total_per_person_per_day(self):
        n = lambda **values: [{"key": key, "quantity": amount, "unit": "g"} for key, amount in values.items()]  # noqa: E731
        entries = [
            {
                "id": 1,
                "date": "2026-10-20",
                "entryType": "dinner",
                "recipe": {"name": "Pasta", "slug": "pasta"},
                "recipeDetail": {},
                "servings": {"planned": 4},
                "nutrition": n(calories=490, proteinContent=27, sodiumContent=200),
            },
            {
                "id": 2,
                "date": "2026-10-20",
                "entryType": "lunch",
                "recipe": {"name": "Soep", "slug": "soep"},
                "recipeDetail": {},
                "nutrition": n(calories=300, proteinContent=12),
            },
            {"id": 3, "date": "2026-10-20", "entryType": "side", "recipe": {"name": "Brood", "slug": "brood"}, "recipeDetail": {}, "nutrition": []},
            {"id": 4, "date": "2026-10-20", "entryType": "dessert", "title": "Uit eten", "recipe": None, "recipeDetail": None},
            {
                "id": 5,
                "date": "2026-10-21",
                "entryType": "dinner",
                "recipe": {"name": "Curry", "slug": "curry"},
                "recipeDetail": {},
                "nutrition": n(calories=650),
            },
        ]
        with (
            mock.patch.object(mealie, "get_meal_plan_with_recipes", new_callable=mock.AsyncMock, return_value=entries),
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://mealie.example"),
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="home"),
        ):
            data = await self.data("get_week_menu", {"start_date": "2026-10-19", "days": 7})
        first, second = data["days"]
        # Per persoon: de som per portie (niet maal de porties); een notitie telt niet, een recept zonder waarden wel als ontbrekend.
        self.assertEqual((first["date"], first["mealsWithoutNutrition"]), ("2026-10-20", 1))
        self.assertEqual({k: v for k, v in first["perPerson"].items() if v is not None}, {"kcal": 790, "proteinG": 39.0, "saltG": 0.5})
        self.assertEqual((second["perPerson"]["kcal"], second["mealsWithoutNutrition"]), (650, 0))

    async def test_search_mealie_recipes(self):
        found = {
            "recipes": [
                {
                    "id": "pasta",
                    "slug": "pasta",
                    "recipeId": "r1",
                    "name": "Pasta",
                    "image": "/api/mealie/recipes/r1/image?v=1",
                    "minutes": 20,
                    "portions": 4,
                    "rating": None,
                    "tags": ["Snel"],
                }
            ],
            "total": 1,
            "page": 1,
            "more": False,
        }
        with (
            mock.patch.object(mealie, "search_recipes", new_callable=mock.AsyncMock, return_value=found) as search,
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://mealie.example"),
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="home"),
        ):
            data = await self.data("search_mealie_recipes", {"query": "pasta", "limit": 5})
        search.assert_called_once_with("pasta", 1, 5)
        self.assertEqual(
            data["recipes"],
            [
                {
                    "slug": "pasta",
                    "name": "Pasta",
                    "minutes": 20,
                    "portions": 4,
                    "kcalPerServing": None,
                    "nutritionPerServing": None,
                    "tags": ["Snel"],
                    "url": "https://mealie.example/g/home/r/pasta",
                }
            ],
        )
        self.assertNotIn("withoutKcal", data)
        self.assertTrue((await self.call(self.token, "search_mealie_recipes", {"query": " "}))["isError"])

    async def test_search_mealie_recipes_on_kcal_per_person(self):
        # Issue #283: een AI vraagt om recepten met hoogstens x kcal per persoon, met of zonder zoekterm.
        items = [
            {"key": "calories", "quantity": 490, "unit": "kcal"},
            {"key": "proteinContent", "quantity": 32, "unit": "g"},
            {"key": "sodiumContent", "quantity": 600, "unit": "mg"},
        ]
        card = {
            "id": "pasta",
            "slug": "pasta",
            "recipeId": "r1",
            "name": "Pasta",
            "image": None,
            "minutes": 20,
            "portions": 4,
            "rating": None,
            "tags": [],
            "kcal": 490,
            "nutrition": items,
        }
        found = {"recipes": [card], "total": 1, "page": 1, "more": False, "withoutValues": 2, "withoutKcal": 2, "indexing": None}
        with (
            mock.patch.object(recipe_nutrition, "search", new_callable=mock.AsyncMock, return_value=found) as search,
            mock.patch.object(mealie, "search_recipes", new_callable=mock.AsyncMock, side_effect=AssertionError("met een grens zoekt de cache")),
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://mealie.example"),
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="home"),
        ):
            data = await self.data("search_mealie_recipes", {"kcal_max": 600, "limit": 5})
            await self.data("search_mealie_recipes", {"query": "pasta", "kcal_min": 700, "kcal_max": 400})
            await self.data("search_mealie_recipes", {"protein_min": 30, "salt_max": 1.5, "sugar_max": 10})
            busy = {**found, "indexing": {"done": 12, "total": 80}}
            search.return_value = busy
            still = await self.data("search_mealie_recipes", {"kcal_min": 300})
            bad = await self.call(self.token, "search_mealie_recipes", {"kcal_max": "veel"})
        self.assertEqual(search.call_args_list[0].args, ("", {"kcal": (None, 600)}, 1, 5))
        self.assertEqual(search.call_args_list[1].args[:2], ("pasta", {"kcal": (400, 700)}), "omgedraaide grenzen")
        self.assertEqual(search.call_args_list[2].args[1], {"protein": (30, None), "sugar": (None, 10), "salt": (None, 1.5)})
        self.assertEqual(search.call_args_list[0].kwargs["wait"], mcp.MCP_KCAL_WAIT)
        recipe = data["recipes"][0]
        self.assertEqual((recipe["kcalPerServing"], data["withoutValues"], data["withoutKcal"]), (490, 2, 2))
        # Zout in gram uit het natrium (600 mg = 1,5 g); een onbekende waarde is null.
        self.assertEqual(
            recipe["nutritionPerServing"],
            {"kcal": 490, "proteinG": 32.0, "fatG": None, "saturatedFatG": None, "carbsG": None, "sugarG": None, "fiberG": None, "saltG": 1.5},
        )
        self.assertIn("voedingswaarden", data["note"])
        self.assertIn("12 van 80", still["note"])
        self.assertTrue(bad["isError"])
        schema = mcp.TOOLS["search_mealie_recipes"]["inputSchema"]
        self.assertEqual(
            set(schema["properties"]) - {"query", "limit"},
            {f"{name}_{side}" for name in ("kcal", "protein", "fat", "carbs", "sugar", "fiber", "salt") for side in ("min", "max")},
        )
        self.assertEqual((schema["properties"]["salt_max"]["type"], schema["properties"]["protein_min"]["type"]), ("number", "integer"))
        self.assertNotIn("query", schema.get("required", []))

    async def test_plan_meal(self):
        created = {"id": 12, "date": "2026-11-03", "entryType": "dinner", "recipe": {"name": "Pasta", "slug": "pasta"}}
        with (
            mock.patch.object(mealie, "create_meal_plan_entry", new_callable=mock.AsyncMock, return_value=created) as create,
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://mealie.example"),
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="home"),
        ):
            data = await self.data("plan_meal", {"date": "2026-11-03", "recipe_slug": "pasta"})
            note = await self.data("plan_meal", {"date": "2026-11-04", "meal": "lunch", "title": "Uit eten", "note": "Bij oma"})
        self.assertEqual(data, {"id": 12, "date": "2026-11-03", "meal": "dinner", "recipe": "Pasta", "url": "https://mealie.example/g/home/r/pasta"})
        self.assertEqual(
            create.call_args_list[0].args[0], {"date": "2026-11-03", "entryType": "dinner", "title": "", "text": "", "recipeSlug": "pasta"}
        )
        self.assertEqual(create.call_args_list[1].args[0], {"date": "2026-11-04", "entryType": "lunch", "title": "Uit eten", "text": "Bij oma"})
        self.assertEqual(note["id"], 12)

    async def test_plan_meal_with_servings(self):
        created = {"id": 13, "date": "2026-11-03", "entryType": "dinner", "recipe": {"name": "Pasta", "slug": "pasta"}, "recipeScale": 0.5}
        with (
            mock.patch.object(mealie, "create_meal_plan_entry", new_callable=mock.AsyncMock, return_value=created) as create,
            mock.patch.object(mealie, "get_recipe", new_callable=mock.AsyncMock, return_value={"id": "r1", "slug": "pasta", "recipeServings": 4}),
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://mealie.example"),
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="home"),
        ):
            data = await self.data("plan_meal", {"date": "2026-11-03", "recipe_slug": "pasta", "servings": 2})
            note = await self.call(self.token, "plan_meal", {"date": "2026-11-03", "title": "Uit eten", "servings": 2})
        self.assertEqual(create.call_args.args[0]["recipeScale"], 0.5, "2 van de 4 porties")
        self.assertEqual(data["servings"], 2)
        self.assertTrue(note["isError"])
        with (
            mock.patch.object(mealie, "create_meal_plan_entry", new_callable=mock.AsyncMock) as create,
            mock.patch.object(mealie, "get_recipe", new_callable=mock.AsyncMock, return_value={"id": "r1", "slug": "pasta"}),
        ):
            unknown = await self.call(self.token, "plan_meal", {"date": "2026-11-03", "recipe_slug": "pasta", "servings": 2})
        self.assertTrue(unknown["isError"])
        self.assertIn("porties", self.text(unknown))
        create.assert_not_called()

    async def test_plan_meal_validates_before_writing(self):
        with mock.patch.object(mealie, "create_meal_plan_entry", new_callable=mock.AsyncMock) as create:
            for args in ({"date": "2026-11-03"}, {"recipe_slug": "pasta"}, {"date": "morgen", "recipe_slug": "pasta"}):
                self.assertTrue((await self.call(self.token, "plan_meal", args))["isError"], args)
        create.assert_not_called()

    async def test_remove_planned_meal(self):
        with mock.patch.object(mealie, "delete_meal_plan_entry", new_callable=mock.AsyncMock, return_value={"id": 7, "deleted": True}) as delete:
            self.assertEqual(await self.data("remove_planned_meal", {"id": 7}), {"id": 7, "deleted": True})
        delete.assert_called_once_with(7)
        with mock.patch.object(mealie, "delete_meal_plan_entry", new_callable=mock.AsyncMock) as delete:
            self.assertTrue((await self.call(self.token, "remove_planned_meal", {}))["isError"])
        delete.assert_not_called()

    async def test_week_menu_defaults_to_this_week_and_validates(self):
        with mock.patch.object(mealie, "get_meal_plan_with_recipes", new_callable=mock.AsyncMock, return_value=[]) as plan:
            await self.data("get_week_menu")
        start, end = plan.call_args.args
        self.assertEqual((__import__("datetime").date.fromisoformat(end) - __import__("datetime").date.fromisoformat(start)).days, 6)
        self.assertEqual(__import__("datetime").date.fromisoformat(start).weekday(), 0)
        bad = await self.call(self.token, "get_week_menu", {"start_date": "morgen"})
        self.assertTrue(bad["isError"])
        self.assertIn("JJJJ-MM-DD", self.text(bad))

    async def test_search_recipes(self):
        found = {
            "total": 5,
            "hasNextPage": True,
            "recipes": [{"title": "Pesto", "webPath": "/allerhande/recept/R-R1/pesto", "totalTime": 20, "servings": 4}],
        }
        with mock.patch.object(ah, "search_recipes", return_value=found) as search:
            data = await self.data("search_allerhande_recipes", {"query": " pasta  pesto ", "page": 1})
        search.assert_called_once_with("pasta pesto", 1)
        self.assertEqual(data["recipes"][0]["url"], "https://www.ah.nl/allerhande/recept/R-R1/pesto")
        self.assertTrue((await self.call(self.token, "search_allerhande_recipes", {"query": "  "}))["isError"])

    async def test_saved_recipes_have_their_nutrition_once_fetched(self):
        saved = {
            "recipes": [
                {
                    "title": "Pasta",
                    "url": "u1",
                    "nutrition": [{"key": "calories", "quantity": 490, "unit": "kcal"}, {"key": "sodiumContent", "quantity": 400, "unit": "mg"}],
                },
                {"title": "Soep", "url": "u2", "nutrition": []},
            ],
            "total": 2,
            "syncedAt": "x",
        }
        with mock.patch.object(ah_recipes, "get", new_callable=mock.AsyncMock, return_value=saved):
            recipes = (await self.data("list_saved_ah_recipes"))["recipes"]
        self.assertEqual((recipes[0]["nutritionPerServing"]["kcal"], recipes[0]["nutritionPerServing"]["saltG"]), (490, 1.0))
        self.assertIsNone(recipes[1]["nutritionPerServing"])

    async def test_saved_recipes_filter_on_all_words(self):
        saved = {"recipes": [{"title": "Pasta pesto", "url": "u1"}, {"title": "Pasta carbonara", "url": "u2"}], "total": 2, "syncedAt": "x"}
        with mock.patch.object(ah_recipes, "get", new_callable=mock.AsyncMock, return_value=saved):
            self.assertEqual((await self.data("list_saved_ah_recipes", {"query": "pasta PESTO"}))["total"], 1)
            self.assertEqual((await self.data("list_saved_ah_recipes"))["total"], 2)

    async def test_saved_recipes_per_group(self):
        saved = {
            "recipes": [
                {"id": "1", "title": "Pasta pesto", "url": "u1"},
                {"id": "2", "title": "Appeltaart", "url": "u2"},
                {"id": "3", "title": "Kwarktaart", "url": "u3"},
            ],
            "total": 3,
            "syncedAt": "x",
            "groups": [
                {"id": "7", "name": "Taarten", "isDefault": False, "count": 2, "recipeIds": ["3", "2"]},
                {"id": "8", "name": "Pasta's", "isDefault": False, "count": 1, "recipeIds": ["1"]},
            ],
        }
        with mock.patch.object(ah_recipes, "get", new_callable=mock.AsyncMock, return_value=saved):
            groups = await self.data("list_ah_recipe_groups")
            self.assertEqual(groups["groups"], [{"id": "7", "name": "Taarten", "count": 2}, {"id": "8", "name": "Pasta's", "count": 1}])
            self.assertEqual(groups["total"], 3)
            cakes = await self.data("list_saved_ah_recipes", {"group": "taarten"})
            self.assertEqual((cakes["group"], [r["title"] for r in cakes["recipes"]]), ("Taarten", ["Kwarktaart", "Appeltaart"]))
            self.assertEqual((await self.data("list_saved_ah_recipes", {"group": "7", "query": "appel"}))["total"], 1)
            self.assertNotIn("group", await self.data("list_saved_ah_recipes"))
            wrong = await self.call(self.token, "list_saved_ah_recipes", {"group": "soepen"})
            self.assertTrue(wrong["isError"])
            self.assertIn("Taarten", self.text(wrong))

    async def test_lists(self):
        await ah_lists.save_snapshot(
            {
                "id": "abc",
                "name": "Weekboodschappen",
                "items": [
                    {
                        "id": "1",
                        "productId": 10,
                        "quantity": 2,
                        "url": "",
                        "product": {"title": "Melk", "brand": "AH", "unitSize": "1 l", "price": 1.25, "isBonus": True},
                    }
                ],
            }
        )
        await ah_lists.set_quantity("abc", 0, 5)
        with mock.patch.object(ah, "get_favorite_lists", return_value=[{"id": "ABC", "name": "Weekboodschappen", "itemCount": 1}]):
            lists = await self.data("list_ah_lists")
        self.assertEqual((lists["lists"][0]["id"], lists["lists"][0]["synced"]), ("ABC", True))
        with mock.patch.object(ah, "get_favorite_list_items", side_effect=AssertionError("lokaal")):
            detail = await self.data("get_ah_list", {"list_id": "abc"})
        item = detail["items"][0]
        self.assertEqual((item["product"], item["quantity"], item["ahQuantity"], item["bonus"]), ("Melk", 5, 2, True))
        self.assertEqual(detail["source"], "lokale kopie")
        self.assertEqual((await self.data("search_ah_list_items", {"query": "melk"}))["matches"][0]["list"], "Weekboodschappen")
        self.assertTrue((await self.call(self.token, "get_ah_list", {}))["isError"])

    async def test_unsynced_list_is_read_live(self):
        live = {"id": "ZZZ", "name": "Live", "items": [{"productId": 1, "quantity": 1, "url": "", "product": {"title": "Brood"}}]}
        with mock.patch.object(ah, "get_favorite_list_items", return_value=live):
            self.assertEqual((await self.data("get_ah_list", {"list_id": "zzz"}))["source"], "live van AH")

    async def test_long_lists_are_cut_off(self):
        items = [{"productId": i, "quantity": 1, "url": "", "product": {"title": f"P{i}"}} for i in range(1, 260)]
        with mock.patch.object(ah, "get_favorite_list_items", return_value={"id": "BIG", "name": "Groot", "items": items}):
            data = await self.data("get_ah_list", {"list_id": "big"})
        self.assertEqual((len(data["items"]), data["total"]), (200, 259))

    async def test_products(self):
        found = [{"webshopId": "42", "title": "Melk", "brand": "AH", "unitSize": "1 l", "price": {"now": 1.25}, "isBonus": False}]
        with mock.patch.object(ah, "search_products", return_value=found) as search:
            data = await self.data("search_ah_products", {"query": "melk", "limit": 50})
        search.assert_called_once_with("melk", 10)  # het maximum
        self.assertEqual((data["products"][0]["price"], data["products"][0]["url"]), (1.25, "https://www.ah.nl/producten/product/wi42"))

    async def test_import_recipe(self):
        with (
            mock.patch.object(mealie, "import_from_url", new_callable=mock.AsyncMock, return_value="pasta-pesto") as imp,
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://mealie.example"),
            mock.patch.object(mealie, "group_slug", new_callable=mock.AsyncMock, return_value="home"),
        ):
            data = await self.data("import_recipe_to_mealie", {"url": "https://www.ah.nl/allerhande/recept/R-R1/pesto"})
        imp.assert_called_once()
        self.assertEqual(data, {"slug": "pasta-pesto", "mealieUrl": "https://mealie.example/g/home/r/pasta-pesto"})

    async def test_import_refuses_addresses_on_your_own_network(self):
        with mock.patch.object(mealie, "import_from_url", new_callable=mock.AsyncMock) as imp:
            for url in (
                "http://localhost:9000/x",
                "http://127.0.0.1/x",
                "http://192.168.1.10/recipe",
                "http://10.0.0.5/",
                "http://169.254.169.254/latest/meta-data",
                "http://[::1]/x",
                "http://nas/recept",
                "http://mealie.local/x",
                "http://box.lan/x",
                "http://service.internal/x",
                "https://LOCALHOST./x",
            ):
                result = await self.call(self.token, "import_recipe_to_mealie", {"url": url})
                self.assertTrue(result["isError"], url)
                self.assertIn("eigen netwerk", self.text(result), url)
        imp.assert_not_called()
        with (
            mock.patch.object(mealie, "import_from_url", new_callable=mock.AsyncMock, return_value="x"),
            mock.patch.object(mealie, "mealie_url", new_callable=mock.AsyncMock, return_value="https://m.example"),
        ):
            for url in ("https://www.ah.nl/allerhande/recept/R-R1/x", "http://93.184.216.34/recipe", "https://recepten.example.org/pasta"):
                self.assertFalse((await self.call(self.token, "import_recipe_to_mealie", {"url": url}))["isError"], url)

    async def test_import_refuses_other_schemes(self):
        with mock.patch.object(mealie, "import_from_url", new_callable=mock.AsyncMock) as imp:
            for url in ("file:///etc/passwd", "javascript:alert(1)", "ftp://x.example/recipe", "gewoon tekst", "http://"):
                self.assertTrue((await self.call(self.token, "import_recipe_to_mealie", {"url": url}))["isError"], url)
        imp.assert_not_called()

    async def test_service_errors_come_back_as_tool_errors(self):
        with mock.patch.object(mealie, "get_meal_plan_with_recipes", new_callable=mock.AsyncMock, side_effect=RuntimeError("Mealie onbereikbaar")):
            result = await self.call(self.token, "get_week_menu")
        self.assertEqual((result["isError"], self.text(result)), (True, "Mealie onbereikbaar"))

    async def test_bad_arguments(self):
        self.assertTrue((await self.call(self.token, "search_ah_products", {"query": "melk", "limit": "veel"}))["isError"])
        reply = (await self.rpc(self.token, "tools/call", {"name": "list_ah_lists", "arguments": "nee"})).get_json()
        self.assertTrue(reply["result"]["isError"])


if __name__ == "__main__":
    unittest.main()


class ToolSwitchTest(McpTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.token = (await self.grant())[0]["access_token"]

    async def switch(self, name, enabled):
        from mealieshopper import server_settings

        await server_settings.set_tools_enabled({name: enabled})

    async def listed(self):
        return {tool["name"] for tool in (await self.rpc(self.token, "tools/list")).get_json()["result"]["tools"]}

    async def test_a_switched_off_tool_is_hidden_and_refused(self):
        self.assertIn("get_week_menu", await self.listed())
        await self.switch("get_week_menu", False)
        self.assertNotIn("get_week_menu", await self.listed())
        self.assertIn("get_ah_list", await self.listed())
        result = await self.call(self.token, "get_week_menu")
        self.assertTrue(result["isError"])
        self.assertIn("uitgezet", result["content"][0]["text"])

    async def test_switching_it_back_on_restores_it(self):
        await self.switch("get_week_menu", False)
        await self.switch("get_week_menu", True)
        self.assertIn("get_week_menu", await self.listed())

    async def test_the_status_marks_disabled_tools(self):
        user = await self.join()
        await self.switch("search_ah_products", False)
        tools = {tool["name"]: tool["enabled"] for tool in (await user.get("/api/mcp/status")).get_json()["tools"]}
        self.assertFalse(tools["search_ah_products"])
        self.assertTrue(tools["get_week_menu"])
