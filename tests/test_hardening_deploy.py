"""De uitrol: de gebruiker van de container (docker-entrypoint.py), alleen https (https_policy.py) en `secret.key`."""

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

from helpers import AppTestCase, run
from test_auth_password import PASSWORD, AuthPasswordTestCase
from test_boot_js import function_source, run_node

from mealieshopper import auth, https_policy, mealie, secret_file

ROOT: Path = Path(__file__).resolve().parent.parent
ENTRYPOINT: Path = ROOT / "docker-entrypoint.py"
HTTPS_ONLY: dict[str, str] = {"MEALIESHOPPER_REQUIRE_HTTPS": "true"}
TLS: dict[str, str] = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "mealieshopper.example.nl"}


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("docker_entrypoint_deploy", ENTRYPOINT)
    assert spec is not None and spec.loader is not None
    module: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


entrypoint: ModuleType = _load()


class FolderCase(unittest.TestCase):
    def setUp(self) -> None:
        self.top = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.top, ignore_errors=True)
        self.top.chmod(0o755)  # mkdtemp geeft 0700: een andere gebruiker moet erdoor kunnen
        self.data = self.top / "data"
        self.data.mkdir()


class TargetUserTest(FolderCase):
    """Welke gebruiker het wordt, zonder root na te rekenen."""

    def ids(self, owner: tuple[int, int] = (0, 0), host_root: bool = True, **env: str) -> Any:
        info = mock.Mock(st_uid=owner[0], st_gid=owner[1])
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(entrypoint.os, "stat", return_value=info),
            mock.patch.object(entrypoint, "_host_root", return_value=host_root),
            mock.patch.object(entrypoint, "_log"),
        ):
            for name in {"PUID", "PGID"} - set(env):
                os.environ.pop(name, None)
            return entrypoint.target_ids(str(self.data))

    def test_the_choice(self) -> None:
        self.assertEqual(self.ids(), (99, 100), "een map van root")
        self.assertEqual(self.ids(owner=(1000, 1001)), (1000, 1001), "de eigenaar die er al is")
        self.assertEqual(self.ids(owner=(1000, 0)), (1000, 100), "nooit vanzelf de groep van root")
        self.assertEqual(self.ids(owner=(1000, 1001), PUID="1234", PGID="55"), (1234, 55))
        self.assertEqual(self.ids(PUID="1234"), (1234, 100))
        self.assertEqual(self.ids(PGID="55"), (99, 55))
        for junk in ("", " ", "abc", "-1", "1.5", "99999999999", "4294967295"):
            self.assertEqual(self.ids(PUID=junk, PGID=junk), (99, 100), repr(junk))

    def test_root_stays_when_asked_or_when_it_is_no_root_on_the_host(self) -> None:
        self.assertIsNone(self.ids(PUID="0"))
        self.assertIsNone(self.ids(host_root=False))
        self.assertEqual(self.ids(host_root=False, PUID="1000", PGID="1000"), (1000, 1000), "wie het zelf kiest, krijgt het")

    def test_the_user_namespace(self) -> None:
        for text, expected in (("0 0 4294967295\n", True), ("0 100000 65536\n", False), ("0 1000 1\n1 100000 65536\n", False)):
            path = self.top / "uid_map"
            path.write_text(text, encoding="ascii")
            self.assertIs(entrypoint._host_root(str(path)), expected, text)
        self.assertTrue(entrypoint._host_root(str(self.top / "weg")))


class LeaveRootTest(FolderCase):
    """De volgorde en de terugval, met nagebootste systeemaanroepen: dit loopt ook zonder root."""

    def leave(self, *, euid: int = 0, may_switch: bool = True, usable: bool = True, folder: str | None = None) -> list[str]:
        steps: list[str] = []
        answers: Iterator[bool] = iter((may_switch, usable))

        def as_user(uid: int, gid: int, check: Any) -> bool:
            steps.append("proef")
            return next(answers)

        with (
            mock.patch.dict(os.environ, {"MEALIESHOPPER_DATA_DIR": folder or str(self.data), "HOME": "/root"}),
            mock.patch.object(entrypoint.os, "geteuid", return_value=euid),
            mock.patch.object(entrypoint, "target_ids", return_value=(99, 100)),
            mock.patch.object(entrypoint, "_as_user", side_effect=as_user),
            mock.patch.object(entrypoint, "take_ownership", side_effect=lambda *_: steps.append("eigenaar") or 0),
            mock.patch.object(entrypoint, "become", side_effect=lambda *_: steps.append("wissel")),
            mock.patch.object(entrypoint, "_log", side_effect=lambda text: steps.append("log:" + text)),
        ):
            entrypoint.leave_root()
            self.home = os.environ["HOME"]
        return steps

    def test_the_ownership_changes_only_when_switching_is_allowed(self) -> None:
        self.assertEqual(self.leave()[:4], ["proef", "eigenaar", "proef", "wissel"])
        self.assertEqual(self.home, "/")
        refused = self.leave(may_switch=False)
        self.assertEqual(refused[0], "proef")
        self.assertNotIn("eigenaar", refused)
        self.assertNotIn("wissel", refused)
        self.assertIn("draait als root", refused[-1])

    def test_a_folder_the_user_cannot_write_keeps_root(self) -> None:
        steps = self.leave(usable=False)
        self.assertNotIn("wissel", steps)
        self.assertIn("draait als root", steps[-1])
        self.assertEqual(self.home, "/root")

    def test_another_user_and_a_system_folder_are_left_alone(self) -> None:
        self.assertEqual(self.leave(euid=1000), [])
        steps = self.leave(folder="/")
        self.assertEqual(len(steps), 1)
        self.assertIn("systeemmap", steps[0])

    def test_the_groups_go_before_the_user(self) -> None:
        order: list[str] = []
        with (
            mock.patch.object(entrypoint.os, "setgroups", side_effect=lambda groups: order.append(f"groups{groups}")),
            mock.patch.object(entrypoint.os, "setgid", side_effect=lambda gid: order.append(f"gid{gid}")),
            mock.patch.object(entrypoint.os, "setuid", side_effect=lambda uid: order.append(f"uid{uid}")),
        ):
            entrypoint.become(99, 100)
        self.assertEqual(order, ["groups[]", "gid100", "uid99"])


class OwnershipTest(FolderCase):
    def test_links_and_the_options_of_home_assistant_are_not_touched(self) -> None:
        (self.data / "images").mkdir()
        (self.data / "images" / "a").write_text("x", encoding="ascii")
        (self.data / "link").symlink_to("/etc/passwd")
        (self.data / "options.json").write_text("{}", encoding="ascii")
        calls: list[tuple[str, bool]] = []
        with mock.patch.object(entrypoint.os, "chown", side_effect=lambda name, *_, dir_fd, follow_symlinks: calls.append((name, follow_symlinks))):
            failures = entrypoint.take_ownership(str(self.data), 12345, 12345)
        self.assertEqual({name for name, _ in calls}, {"a", "images", "link", "."})
        self.assertEqual({follow for _, follow in calls}, {False})
        names = [name for name, _ in calls]
        self.assertLess(names.index("a"), names.index("images"), "een map pas na haar inhoud")
        self.assertEqual(names[-1], ".")
        self.assertEqual(failures, 4, "de eigenaar veranderde niet: dat telt als mislukt")

    def test_it_gives_up_on_a_file_system_that_refuses(self) -> None:
        for number in range(200):
            (self.data / str(number)).touch()
        with mock.patch.object(entrypoint.os, "chown", side_effect=PermissionError) as chown:
            self.assertEqual(entrypoint.take_ownership(str(self.data), 12345, 12345), entrypoint.MAX_CHOWN_FAILURES)
        self.assertEqual(chown.call_count, entrypoint.MAX_CHOWN_FAILURES)

    def test_a_folder_that_is_right_is_skipped(self) -> None:
        (self.data / "images").mkdir()
        for number in range(50):
            (self.data / "images" / str(number)).touch()
        info = self.data.stat()
        real = os.stat
        with mock.patch.object(entrypoint.os, "stat", side_effect=real) as looked:
            self.assertEqual(entrypoint.take_ownership(str(self.data), info.st_uid, info.st_gid), 0)
        self.assertLess(looked.call_count, 5, "een gewone start loopt niet door de afbeeldingen")


@unittest.skipUnless(os.name == "posix" and os.geteuid() == 0, "vraagt root")
class RealSwitchTest(FolderCase):
    """Het echte startpunt als root op een tijdelijke map."""

    SHOW = 'id -u; id -g; id -G; echo x > "$MEALIESHOPPER_DATA_DIR/new" && echo wrote; echo "$RP_NAME"; exit 7'

    def start(self, **env: str) -> tuple[list[str], str]:
        clean = {k: v for k, v in os.environ.items() if k not in ("PUID", "PGID", "RP_NAME")}
        done = subprocess.run(
            [sys.executable, str(ENTRYPOINT), "sh", "-c", self.SHOW],
            env={**clean, "MEALIESHOPPER_DATA_DIR": str(self.data), "MEALIESHOPPER_OPTIONS_FILE": str(self.data / "options.json"), **env},
            capture_output=True,
            text=True,
            timeout=30,
            cwd="/",
        )
        self.assertEqual(done.returncode, 7, done.stderr)
        return done.stdout.splitlines(), done.stderr

    def owner(self, name: str) -> tuple[int, int]:
        info = (self.data / name).lstat()
        return info.st_uid, info.st_gid

    def setUp(self) -> None:
        super().setUp()
        if not entrypoint._host_root():
            self.skipTest("root in een user namespace")
        for name in ("auth.sqlite3", "secret.key"):
            (self.data / name).write_text("x", encoding="ascii")
            (self.data / name).chmod(0o600)

    def test_a_folder_of_root_moves_to_the_ordinary_user(self) -> None:
        outside = self.top / "outside"
        outside.write_text("x", encoding="ascii")
        (self.data / "link").symlink_to(outside)
        (self.data / "options.json").write_text(json.dumps({"rp_name": "thuis"}), encoding="utf-8")
        (self.data / "options.json").chmod(0o600)
        out, log = self.start()
        self.assertEqual(out, ["99", "100", "100", "wrote", "thuis"])
        self.assertIn("99:100", log)
        for name in (".", "auth.sqlite3", "secret.key", "link", "new"):
            self.assertEqual(self.owner(name), (99, 100), name)
        self.assertEqual(self.owner("options.json"), (0, 0))
        self.assertEqual(outside.stat().st_uid, 0)
        out, _ = self.start(PUID="1234", PGID="1235")
        self.assertEqual(out[:4], ["1234", "1235", "1235", "wrote"], "een andere keuze later")
        self.assertEqual(self.owner("secret.key"), (1234, 1235))

    def test_root_stays_when_the_user_cannot_reach_the_data(self) -> None:
        self.top.chmod(0o700)
        out, log = self.start()
        self.assertEqual((out[0], out[3]), ("0", "wrote"))
        self.assertIn("draait als root", log)

    def test_puid_zero_keeps_root(self) -> None:
        self.assertEqual(self.start(PUID="0")[0][0], "0")
        self.assertEqual(self.owner("auth.sqlite3"), (0, 0))


class RequireHttpsTest(AuthPasswordTestCase):
    async def test_http_keeps_working_by_default(self) -> None:
        reply = await self.setup_password()
        self.assertEqual(reply.status_code, 200)
        self.assertNotIn("Secure", reply.headers["Set-Cookie"])
        self.assertNotIn("Strict-Transport-Security", reply.headers)
        self.assertEqual((await self.client.get("/")).status_code, 200)
        reply = await self.client.get("/healthz", headers=TLS)
        self.assertNotIn("Strict-Transport-Security", reply.headers, "zonder de keuze ook over https geen HSTS")

    async def test_with_the_setting_http_is_refused_and_https_works(self) -> None:
        with mock.patch.dict(os.environ, HTTPS_ONLY):
            for method, path in (
                ("post", "/api/auth/password"),
                ("post", "/api/auth/password/login"),
                ("post", "/api/auth/password/mfa"),
                ("post", "/api/auth/register/options"),
                ("get", "/api/auth/status"),
                ("get", "/api/auth/oidc/start"),
                ("get", "/api/invites/abc"),
                ("get", "/api/mealplan"),
                ("get", "/api/connectors/status"),
                ("get", "/oauth/authorize"),
                ("post", "/oauth/token"),
                ("post", "/oauth/register"),
                ("post", "/mcp"),
                ("get", "/.well-known/oauth-authorization-server"),
            ):
                reply = await getattr(self.client, method)(path, **({"json": {}} if method == "post" else {}))
                self.assertEqual(reply.status_code, 403, path)
                self.assertEqual(reply.get_json()["code"], "https_required", path)
                self.assertNotIn("Set-Cookie", reply.headers, path)
            for path in ("/", "/offers", "/settings/link"):
                reply = await self.client.get(path)
                self.assertEqual(reply.status_code, 403, path)
                text = reply.get_data(as_text=True)
                self.assertIn("X-Forwarded-Proto: https", text)
                self.assertIn("lang=en", text)
            for path in ("/healthz", "/static/app.js", "/favicon.ico"):
                reply = await self.client.get(path)
                self.assertEqual(reply.status_code, 200, path)
                self.assertNotIn("Strict-Transport-Security", reply.headers, "HSTS over http telt niet")
            self.assertFalse(await auth.credentials_exist(), "er is niets ingesteld over http")

            reply = await self.client.post(
                "/api/auth/password", json={"username": "admin", "password": PASSWORD}, headers={**TLS, "X-Forwarded-For": "192.168.1.9"}
            )
            self.assertEqual(reply.status_code, 200)
            self.assertIn("Secure", reply.headers["Set-Cookie"])
            self.assertEqual(reply.headers["Strict-Transport-Security"], "max-age=2592000")
            token = re.search(rf"{auth.SESSION_COOKIE_NAME}=([^;]+)", reply.headers["Set-Cookie"])
            assert token is not None
            cookie = {"Cookie": f"{auth.SESSION_COOKIE_NAME}={token.group(1)}"}
            guest = self.new_client()
            self.assertTrue((await guest.get("/api/auth/status", headers={**TLS, **cookie})).get_json()["authenticated"])
            self.assertEqual((await guest.get("/api/auth/status", headers=cookie)).status_code, 403, "een sessie over http ook niet")

    async def test_the_message_follows_the_language(self) -> None:
        with mock.patch.dict(os.environ, HTTPS_ONLY):
            self.assertIn("werkt alleen via https", (await self.client.get("/api/auth/status")).get_json()["error"])
            reply = await self.client.get("/api/auth/status", headers={"Cookie": "ms_lang=en"})
            self.assertIn("only works over https", reply.get_json()["error"])

    async def test_the_machine_itself_may_use_http(self) -> None:
        async def status(client: str, host: str) -> tuple[int, str]:
            async with self.app.test_request_context("/api/auth/status", headers={"Host": host, "Remote-Addr": client}):
                answer = await self.app.full_dispatch_request()
                return answer.status_code, answer.headers.get("Strict-Transport-Security", "")

        with mock.patch.dict(os.environ, HTTPS_ONLY):
            for client, host in (("127.0.0.1", "127.0.0.1:8000"), ("127.0.0.1", "localhost:8000"), ("::1", "[::1]:8000")):
                self.assertEqual(await status(client, host), (200, ""), host)
            for client, host in (("127.0.0.1", "mealieshopper.example.nl"), ("192.168.1.9", "localhost:8000"), ("192.168.1.9", "192.168.1.20:5959")):
                self.assertEqual((await status(client, host))[0], 403, f"{client} {host}")

    async def test_the_session_cookie_is_secure_even_from_the_machine_itself(self) -> None:
        for env, secure in (({}, False), (HTTPS_ONLY, True)):
            with mock.patch.dict(os.environ, env):
                async with self.app.test_request_context("/", headers={"Host": "localhost", "Remote-Addr": "127.0.0.1"}):
                    for reply in (await auth.cookie_response({}, "token"), await auth.clear_cookie_response({})):
                        self.assertIs("Secure" in reply.headers["Set-Cookie"], secure)

    def test_the_values_of_the_setting(self) -> None:
        for value, expected in (("", False), ("false", False), ("0", False), ("ja", False), ("true", True), ("1", True), (" ON ", True)):
            with mock.patch.dict(os.environ, {"MEALIESHOPPER_REQUIRE_HTTPS": value}):
                self.assertIs(https_policy.required(), expected, value)


class HttpNoticeTest(AppTestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is niet geïnstalleerd")
    def test_the_page_knows_when_it_came_over_http(self) -> None:
        source = function_source((ROOT / "static" / "app.js").read_text(encoding="utf-8"), "openedOverHttp")
        urls = {
            "http://192.168.1.20:5959/": True,
            "http://nas:5959/": True,
            "http://127.example.nl/": True,
            "https://mealieshopper.example.nl/": False,
            "http://localhost:8000/": False,
            "http://app.localhost/": False,
            "http://127.0.0.1:8000/": False,
            "http://[::1]:8000/": False,
        }
        script = f"{source}\nconsole.log(JSON.stringify({json.dumps(list(urls))}.map((url) => openedOverHttp(new URL(url)))));"
        self.assertEqual(dict(zip(urls, run_node(self, script), strict=True)), urls)  # type: ignore[arg-type]

    def test_the_notice_starts_hidden_and_stands_where_you_sign_in(self) -> None:
        page = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        for part, end in (('id="auth-gate"', "</section>"), ('id="invite-gate"', "</section>"), ('id="profile-security"', 'id="profile-ai"')):
            block = page.split(part, 1)[1].split(end, 1)[0]
            self.assertRegex(block, r'data-http-notice hidden data-i18n="http\.notice"', part)
        self.assertIn('id="mealie-http-notice" hidden', page)

    async def test_the_mealie_status_names_a_public_http_address(self) -> None:
        for url, expected in (
            ("http://mealie.example.com", True),
            ("http://8.8.8.8:9000", True),
            ("https://mealie.example.com", False),
            ("http://mealie:9000", False),
            ("http://homeassistant.local:9925", False),
            ("http://192.168.1.20:9925", False),
            ("http://100.64.0.3:9925", False),
            ("http://[fd00::1]:9000", False),
            ("http://[kapot", False),
            ("", False),
        ):
            self.assertIs(mealie.plain_public_url(url), expected, url)
        with mock.patch.dict(os.environ, {"MEALIE_URL": "http://mealie.example.com", "MEALIE_API_TOKEN": "t"}), tempfile.TemporaryDirectory() as tmp:
            os.environ["MEALIESHOPPER_DATA_DIR"] = tmp
            with mock.patch.object(mealie, "week_start", new_callable=mock.AsyncMock, return_value={}):
                self.assertTrue((await mealie.status())["plainPublicUrl"])


class SecretFileTest(FolderCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.data / "secret.key"

    def mode(self) -> int:
        return stat.S_IMODE(self.path.stat().st_mode)

    def test_a_new_file_is_complete_and_private(self) -> None:
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        self.assertTrue(secret_file.create(self.path, "a" * 64))
        self.assertEqual((self.path.read_text(encoding="ascii"), self.mode()), ("a" * 64, 0o600))
        self.assertFalse(secret_file.create(self.path, "b" * 64), "een bestaand bestand blijft")
        self.assertEqual(self.path.read_text(encoding="ascii"), "a" * 64)
        self.assertEqual(os.listdir(self.data), ["secret.key"], "geen tijdelijk bestand")

    def test_a_file_system_without_hard_links(self) -> None:
        with mock.patch.object(secret_file.os, "link", side_effect=PermissionError):
            self.assertTrue(secret_file.create(self.path, "a" * 64))
            self.assertFalse(secret_file.create(self.path, "b" * 64))
        self.assertEqual((self.path.read_text(encoding="ascii"), self.mode()), ("a" * 64, 0o600))
        self.assertEqual(os.listdir(self.data), ["secret.key"])

    def test_the_rights_of_an_existing_file_are_tightened_and_a_refusal_is_no_error(self) -> None:
        self.path.write_text("a" * 64, encoding="ascii")
        self.path.chmod(0o644)
        env = {"MEALIESHOPPER_DATA_DIR": str(self.data), "MEALIESHOPPER_AUTH_SECRET": "", "JWT_SECRET": ""}
        with mock.patch.dict(os.environ, env):
            auth._master_secrets.clear()
            self.addCleanup(auth._master_secrets.clear)
            with mock.patch.object(Path, "chmod", side_effect=PermissionError("nee")), self.assertLogs(secret_file.log, "WARNING"):
                self.assertEqual(run(auth.master_secret()), "a" * 64)
            self.assertEqual(self.mode(), 0o644)
            auth._master_secrets.clear()
            self.assertEqual(run(auth.master_secret()), "a" * 64)
            self.assertEqual(self.mode(), 0o600)

    def test_a_link_keeps_its_target_as_it_is(self) -> None:
        target = self.top / "elders"
        target.write_text("a" * 64, encoding="ascii")
        target.chmod(0o644)
        self.path.symlink_to(target)
        secret_file.tighten(self.path)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)


class MovedSecretTest(AuthPasswordTestCase):
    """Wat de handleiding belooft over `MEALIESHOPPER_AUTH_SECRET` op een bestaande installatie."""

    async def test_the_contents_of_the_file_keep_everything_and_another_value_does_not(self) -> None:
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_AUTH_SECRET": ""}):
            await self.setup_password()
            await self.enable_mfa()
            await auth.set_secret("MEALIE_API_TOKEN", "token")
            text = (auth.data_dir() / "secret.key").read_text(encoding="ascii")

        async def seen() -> tuple[bool, str]:
            return (await self.client.get("/api/auth/status")).get_json()["authenticated"], await auth.get_secret("MEALIE_API_TOKEN")

        with mock.patch.dict(os.environ, {"MEALIESHOPPER_AUTH_SECRET": text}):
            (auth.data_dir() / "secret.key").rename(auth.data_dir() / "bewaard")
            self.assertEqual(await seen(), (True, "token"))
            (auth.data_dir() / "bewaard").rename(auth.data_dir() / "secret.key")
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_AUTH_SECRET": "een-andere-waarde"}):
            self.assertEqual(await seen(), (False, ""))
            self.assertEqual(
                (await self.post("/api/auth/password/login", {"username": "admin", "password": PASSWORD}, self.new_client())).status_code, 200
            )
        with mock.patch.dict(os.environ, {"MEALIESHOPPER_AUTH_SECRET": ""}):
            self.assertEqual(await seen(), (True, "token"), "zonder de variabele is alles er weer")


if __name__ == "__main__":
    unittest.main()
