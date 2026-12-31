"""Inloggen en de eerste start: wie telt mee voor welke grens, wie mag een nieuwe installatie instellen, en wat vraagt een
nieuwe of verwijderde passkey."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from typing import Any
from unittest import mock

import jwt
from helpers import AppClient, ReadResponse, db
from test_auth_password import AuthPasswordTestCase
from test_users import ANNA, PASSWORD, FakeAuthenticator, UsersTestCase

from mealieshopper import audit, auth, auth_password, first_run, throttle

AWAY = "203.0.113."  # adressen op internet, zoals de proxy ze doorgeeft


def from_address(address: str) -> dict[str, str]:
    return {"X-Forwarded-For": address, "X-Forwarded-Proto": "https"}


async def age_session(client: AppClient, user_id: str = "owner", name: str = "admin", seconds: int = 3600) -> None:
    """Dezelfde browser, met een sessie die `seconds` geleden met een inlog begon."""
    token = await auth.create_token(user_id, name, auth_time=int(auth.utcnow().timestamp()) - seconds)
    client.set_cookie(auth.SESSION_COOKIE_NAME, token)


class LoginLimitTest(UsersTestCase):
    async def login(self, client: AppClient, password: str = PASSWORD, name: str = "admin", address: str = "") -> ReadResponse:
        body = {"username": name, "password": password}
        return await client.post("/api/auth/password/login", json=body, headers=from_address(address) if address else {})

    async def fill_the_shared_limit(self) -> None:
        for n in range(auth_password.ATTEMPTS_PER_WINDOW_TOTAL):
            await self.login(self.client_for(self.app), "fout", address=f"{AWAY}{n + 1}")

    async def test_visitors_from_outside_are_limited_together_and_home_keeps_working(self) -> None:
        await self.fill_the_shared_limit()
        stranger = self.client_for(self.app)
        self.assertEqual((await self.login(stranger, address=f"{AWAY}200")).status_code, 429, "nog steeds een grens voor iedereen samen")
        self.assertEqual((await self.login(self.client_for(self.app), address="192.168.1.20")).status_code, 200, "thuis telt apart")

    async def test_a_known_browser_has_its_own_limit(self) -> None:
        await self.fill_the_shared_limit()
        for _ in range(auth_password.ATTEMPTS_PER_WINDOW):  # en het eigen adres is ook dicht
            await self.login(self.client_for(self.app), "fout", address="192.168.1.20")
        self.assertEqual((await self.login(self.admin, address=f"{AWAY}200")).status_code, 200)
        for _ in range(auth_password.ATTEMPTS_PER_WINDOW):
            self.assertEqual((await self.login(self.admin, "fout", address=f"{AWAY}200")).status_code, 401)
        self.assertEqual((await self.login(self.admin, address=f"{AWAY}200")).status_code, 429, "ook een bekende browser raadt niet door")

    async def test_the_device_cookie_only_counts_for_its_own_user(self) -> None:
        anna = await self.join("anna", ANNA)
        await self.fill_the_shared_limit()
        self.assertEqual((await self.login(anna, address=f"{AWAY}200")).status_code, 429)
        self.assertEqual((await self.login(anna, ANNA, "anna", address=f"{AWAY}200")).status_code, 200)
        stranger = self.client_for(self.app)
        forged = jwt.encode({"purpose": "device", "sub": "owner", "did": "x"}, "een-andere-sleutel-van-32-tekens!", algorithm="HS256")
        stranger.set_cookie(auth._device_cookie("owner"), forged)
        self.assertEqual((await self.login(stranger, address=f"{AWAY}200")).status_code, 429)

    async def test_the_device_cookie_is_not_a_session(self) -> None:
        cookie = self.admin.get_cookie(auth._device_cookie("owner"), path=auth.DEVICE_COOKIE_PATH)
        assert cookie is not None
        self.assertTrue(cookie.has_nonstandard_attr("HttpOnly"))
        stranger = self.client_for(self.app)
        stranger.set_cookie(auth.SESSION_COOKIE_NAME, str(cookie.value))
        self.assertFalse((await stranger.get("/api/auth/status")).get_json()["authenticated"])

    async def test_a_renewed_session_gets_the_device_cookie_too(self) -> None:
        """Wie al ingelogd was voor deze versie, krijgt de apparaatcookie bij de eerstvolgende verlenging."""
        client = self.client_for(self.app)
        yesterday = auth.utcnow().timestamp() - 2 * 86400
        token = await auth.create_token("owner", "admin")
        claims = {**jwt.decode(token, options={"verify_signature": False}), "iat": yesterday, "auth_time": int(yesterday)}
        client.set_cookie(auth.SESSION_COOKIE_NAME, jwt.encode(claims, await auth.signing_secret(), algorithm="HS256"))
        await client.get("/api/auth/status")
        self.assertIsNotNone(client.get_cookie(auth._device_cookie("owner"), path=auth.DEVICE_COOKIE_PATH))

    async def test_a_signed_in_user_has_a_limit_of_their_own(self) -> None:
        anna = await self.join("anna", ANNA)
        await self.fill_the_shared_limit()
        change = {"password": "een-nieuw-wachtwoord-9", "currentPassword": "fout"}
        for _ in range(auth_password.ATTEMPTS_PER_WINDOW):
            self.assertEqual((await self.post("/api/auth/password", change)).status_code, 403)
        self.assertEqual((await self.post("/api/auth/password", {**change, "currentPassword": PASSWORD})).status_code, 429)
        self.assertEqual((await self.post("/api/auth/password", {**change, "currentPassword": ANNA}, anna)).status_code, 200)
        self.assertEqual((await self.login(self.admin)).status_code, 200, "inloggen staat los van deze teller")

    async def test_old_counters_are_cleaned_up(self) -> None:
        await self.login(self.client_for(self.app), "fout", address=f"{AWAY}1")
        with closing(db()) as conn, conn:
            conn.execute("UPDATE login_attempts SET window_start = '2000-01-01T00:00:00+00:00'")
        await self.login(self.client_for(self.app), "fout", address=f"{AWAY}2")
        with closing(db()) as conn:
            self.assertEqual({row[0] for row in conn.execute("SELECT key FROM login_attempts")}, {f"ip:{AWAY}2", "alle"})


class FirstRunTest(AuthPasswordTestCase):
    ROUTES: dict[str, dict[str, Any]] = {
        "/api/auth/open": {"confirm": True},
        "/api/auth/password": {"username": "admin", "password": PASSWORD},
        "/api/auth/register/options": {"username": "admin"},
        "/api/auth/register/verify": {"username": "admin"},
    }

    async def send(self, path: str, body: dict[str, Any], address: str = f"{AWAY}9") -> ReadResponse:
        return await self.new_client().post(path, json=body, headers=from_address(address))

    async def code(self) -> str:
        return first_run.shown(await first_run.setup_code())

    async def test_every_way_to_set_up_asks_for_the_code_from_a_public_address(self) -> None:
        for path, body in self.ROUTES.items():
            for extra in ({}, {"setupCode": "AAAA-AAAA-AAAA"}):
                response = await self.send(path, {**body, **extra})
                self.assertEqual((response.status_code, response.get_json()["setupCodeRequired"]), (403, True), path)
        self.assertFalse(await auth.credentials_exist())
        self.assertEqual(await auth.auth_mode(), "")

    async def test_the_code_from_the_log_opens_each_way(self) -> None:
        with self.assertLogs("mealieshopper.first_run", "WARNING") as seen:
            first_run._announced.clear()
            self.assertTrue((await self.new_client().get("/api/onboarding/status", headers=from_address(f"{AWAY}9"))).get_json()["setupCodeRequired"])
        code = await self.code()
        self.assertIn(code, seen.output[0])
        phone = FakeAuthenticator(origin="https://localhost")
        options = await self.send("/api/auth/register/options", {"setupCode": code.lower()})
        self.assertEqual(options.status_code, 200, options.get_json())
        credential = phone.create(options.get_json()["options"]["challenge"])
        self.assertEqual((await self.send("/api/auth/register/verify", {"credential": credential})).status_code, 403)
        done = await self.send("/api/auth/register/verify", {"credential": credential, "setupCode": code})
        self.assertEqual(done.status_code, 200, done.get_json())
        self.assertEqual(await auth.get_setting(first_run.SETTING_CODE), "", "de code vervalt")

    async def test_the_code_opens_password_and_open_mode(self) -> None:
        self.assertEqual((await self.send("/api/auth/open", {"confirm": True, "setupCode": await self.code()})).status_code, 200)
        # Een installatie zonder beveiliging vraagt nooit om een code, ook niet voor een later wachtwoord.
        self.assertFalse((await self.new_client().get("/api/onboarding/status", headers=from_address(f"{AWAY}9"))).get_json()["setupCodeRequired"])
        self.assertEqual((await self.send("/api/auth/password", self.ROUTES["/api/auth/password"])).status_code, 200)

    async def test_the_own_network_needs_no_code(self) -> None:
        for address in ("192.168.1.20", "10.0.0.4", "127.0.0.1", "fd00::2"):
            status = (await self.new_client().get("/api/onboarding/status", headers=from_address(address))).get_json()
            self.assertFalse(status["setupCodeRequired"], address)
        self.assertEqual((await self.send("/api/auth/password", self.ROUTES["/api/auth/password"], "192.168.1.20")).status_code, 200)

    async def test_a_proxy_that_hides_the_address_counts_as_public(self) -> None:
        response = await self.new_client().post("/api/auth/open", json={"confirm": True}, headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(response.status_code, 403)

    async def test_guessing_the_code_is_limited_per_address(self) -> None:
        body = {"confirm": True, "setupCode": "AAAA-AAAA-AAAA"}
        for _ in range(auth_password.ATTEMPTS_PER_WINDOW):
            self.assertEqual((await self.send("/api/auth/open", body)).status_code, 403)
        right = {**body, "setupCode": await self.code()}
        self.assertEqual((await self.send("/api/auth/open", right)).status_code, 429)
        self.assertEqual((await self.send("/api/auth/open", right, f"{AWAY}10")).status_code, 200)

    async def test_an_unreadable_code_is_replaced(self) -> None:
        await self.code()
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_AUTH_SECRET": "een-ander-geheim"}):
            self.assertEqual(len(await first_run.setup_code()), first_run.CODE_LENGTH)


class ConfirmIdentityTest(UsersTestCase):
    async def options(self, client: AppClient | None = None, **body: Any) -> ReadResponse:
        return await self.post("/api/auth/register/options", body, client)

    async def add(self, phone: FakeAuthenticator, client: AppClient | None = None, **body: Any) -> ReadResponse:
        options = await self.options(client, **body)
        self.assertEqual(options.status_code, 200, options.get_json())
        return await self.post("/api/auth/register/verify", {"credential": phone.create(options.get_json()["options"]["challenge"])}, client)

    async def test_an_older_session_confirms_with_the_password(self) -> None:
        await age_session(self.admin)
        asked = await self.options()
        self.assertEqual((asked.status_code, asked.get_json()["methods"]), (403, {"password": True, "mfa": False, "passkey": False}))
        self.assertEqual((await self.options(confirm={"password": "fout"})).status_code, 403)
        self.assertEqual((await self.add(FakeAuthenticator(), confirm={"password": PASSWORD})).status_code, 200)

    async def test_an_older_session_confirms_with_a_passkey_it_has(self) -> None:
        phone = FakeAuthenticator()
        await self.add(phone)
        await age_session(self.admin)
        challenge = (await self.post("/api/auth/confirm/options")).get_json()["options"]["challenge"]
        self.assertEqual((await self.options(confirm={"credential": FakeAuthenticator().get(challenge)})).status_code, 403)
        challenge = (await self.post("/api/auth/confirm/options")).get_json()["options"]["challenge"]
        proof = {"credential": phone.get(challenge)}
        self.assertEqual((await self.options(confirm=proof)).status_code, 200)
        self.assertEqual((await self.options(confirm=proof)).status_code, 400, "een bevestiging werkt een keer")

    async def test_two_step_verification_needs_the_code_too(self) -> None:
        secret = (await self.post("/api/auth/mfa/start")).get_json()["secret"].replace(" ", "")
        codes = (await self.post("/api/auth/mfa/confirm", {"code": auth_password.totp_code(secret)})).get_json()["recoveryCodes"]
        await age_session(self.admin)
        self.assertEqual((await self.options(confirm={"password": PASSWORD})).get_json().get("mfaRequired"), True)
        self.assertEqual((await self.options(confirm={"password": PASSWORD, "code": codes[0]})).status_code, 200)

    async def test_an_account_with_only_oidc_signs_in_again(self) -> None:
        with closing(db()) as conn, conn:
            conn.execute("DELETE FROM password_credentials")
            conn.execute("INSERT INTO oidc_identities VALUES ('https://id.example', 'x', 'owner', 'x')")
        await age_session(self.admin)
        refused = await self.options()
        self.assertEqual(refused.status_code, 403)
        self.assertNotIn("confirmRequired", refused.get_json())
        await age_session(self.admin, seconds=30)
        self.assertEqual((await self.options()).status_code, 200)

    async def test_a_first_password_next_to_a_passkey_needs_it_too(self) -> None:
        await self.add(FakeAuthenticator())
        with closing(db()) as conn, conn:
            conn.execute("DELETE FROM password_credentials")
        await age_session(self.admin)
        new = {"username": "admin", "password": "een-nieuw-wachtwoord-9"}
        self.assertTrue((await self.post("/api/auth/password", new)).get_json()["confirmRequired"])
        await age_session(self.admin, seconds=30)
        self.assertEqual((await self.post("/api/auth/password", new)).status_code, 200)

    async def test_a_challenge_has_one_purpose_and_expires(self) -> None:
        phone = FakeAuthenticator()
        await self.add(phone)
        for purpose in ("confirm:owner", "register:owner"):
            other = auth.b64url_encode(await auth.issue_challenge(purpose))
            self.assertEqual((await self.post("/api/auth/login/verify", {"credential": phone.get(other)})).status_code, 400)
        login = (await self.post("/api/auth/login/options")).get_json()["options"]["challenge"]
        later = auth.utcnow() + auth.timedelta(seconds=auth.CHALLENGE_SECONDS + 1)
        with mock.patch.object(auth, "utcnow", return_value=later):
            self.assertEqual((await self.post("/api/auth/login/verify", {"credential": phone.get(login)})).status_code, 400)
        self.assertEqual((await self.post("/api/auth/login/verify", {"credential": phone.get(login)})).status_code, 200)

    async def test_asking_for_a_challenge_writes_nothing(self) -> None:
        await self.add(FakeAuthenticator())
        with closing(db()) as conn:
            count = "SELECT COUNT(*) FROM auth_challenges"
            before = conn.execute(count).fetchone()[0]
            for _ in range(5):
                await self.post("/api/auth/login/options", client=self.client_for(self.app))
            self.assertEqual(conn.execute(count).fetchone()[0], before)


class RejectedRowsTest(UsersTestCase):
    def rows(self) -> list[sqlite3.Row]:
        with closing(db(audit)) as conn:
            return list(conn.execute("SELECT * FROM audit_log WHERE service = 'mcp' ORDER BY id"))

    async def reject(self, address: str) -> None:
        response = await self.client_for(self.app).post("/mcp", json={}, headers=from_address(address))
        self.assertEqual(response.status_code, 401)

    async def test_an_address_writes_a_bounded_number_of_rows(self) -> None:
        for _ in range(audit.ANONYMOUS_ROWS_PER_ADDRESS + 15):
            await self.reject(f"{AWAY}1")
        rows = self.rows()
        self.assertEqual(len(rows), audit.ANONYMOUS_ROWS_PER_ADDRESS + 1)
        self.assertIn("alleen geteld", rows[-1]["error"])
        await self.reject(f"{AWAY}2")
        self.assertEqual(len(self.rows()), len(rows) + 1, "een ander adres heeft eigen regels")

    async def test_all_addresses_together_are_bounded_and_the_rest_is_counted(self) -> None:
        budget = self.app.extensions["mealieshopper_anonymous_rows"]
        with mock.patch.object(budget, "total", 3):
            for n in range(8):
                await self.reject(f"{AWAY}{n + 1}")
            self.assertEqual(len(self.rows()), 4)
            budget._started -= audit.ANONYMOUS_PERIOD
            await self.reject(f"{AWAY}50")
        self.assertIn("5 verzoeken zonder inlog", self.rows()[-2]["error"])

    async def test_anonymous_oauth_requests_count_too(self) -> None:
        for _ in range(audit.ANONYMOUS_ROWS_PER_ADDRESS + 5):
            await self.client_for(self.app).post("/oauth/revoke", data={"token": "x"}, headers=from_address(f"{AWAY}1"))
        self.assertEqual(len(self.rows()), audit.ANONYMOUS_ROWS_PER_ADDRESS + 1)


def test_a_throttle_counts_per_key_and_forgets_after_the_period() -> None:
    limit = throttle.Throttle(2, 60)
    with mock.patch.object(throttle.time, "monotonic", return_value=1000.0) as clock:
        assert [limit.allow("a") for _ in range(3)] == [True, True, False]
        assert limit.allow("b")
        clock.return_value = 1060.0
        assert limit.allow("a")
