"""Inloggen met gebruikersnaam en wachtwoord, met optionele tweestapsverificatie (TOTP).

Bedoeld voor installaties zonder domeinnaam, waar passkeys niet werken (WebAuthn vraagt
HTTPS en een domeinnaam). Elke gebruiker (de eigenaar en wie die uitnodigt) heeft een eigen
wachtwoord en eigen MFA; de sessie is dezelfde cookie als bij een passkey.

Veiligheid in het kort:
- Wachtwoorden worden met scrypt gehasht (eigen zout per wachtwoord), nooit bewaard of gelogd.
- Een foute poging kost altijd evenveel rekentijd, ook bij een onbekende gebruikersnaam.
- Mislukte pogingen zijn begrensd, en de tellers staan in de database (zie `login_limits`): zonder inlog per adres en samen, op
  een browser waarop je eerder inlogde met een eigen teller, en voor wie al is ingelogd een teller per gebruiker.
- Het TOTP-geheim staat versleuteld in de database; een code werkt maar één keer.
- Herstelcodes (16 tekens, 80 bit) worden alleen als SHA-256 bewaard en werken één keer.
- Een nieuw wachtwoord of een uitgezette MFA maakt alle sessies van die gebruiker ongeldig.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import secrets
import struct
import time
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import aiosqlite
import jwt
from quart import Quart, Response, jsonify, request

from . import auth, forwarded, request_body
from .i18n import tr

OWNER_ID = auth.OWNER_ID

SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 128 * 1024 * 1024

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 256
MAX_USERNAME_LENGTH = 64

TOTP_DIGITS = 6
TOTP_PERIOD = 30
TOTP_WINDOW = 1  # een stap eerder of later, voor een klok die een beetje afwijkt
RECOVERY_CODE_COUNT = 8
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # geen 0/O en 1/I

MFA_TICKET_SECONDS = 5 * 60

ATTEMPTS_PER_WINDOW = 5
ATTEMPTS_PER_WINDOW_TOTAL = 25
ATTEMPT_WINDOW = timedelta(minutes=15)
LOCK_DURATION = timedelta(minutes=15)


# ---------------------------------------------------------------- wachtwoord
#
# hash_password en verify_password zijn puur rekenwerk en blijven synchroon. De routes roepen ze via
# `asyncio.to_thread` aan (`_hash_in_thread`, `_matches`), zodat scrypt de event loop niet ophoudt.


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=SCRYPT_MAXMEM, dklen=32)
    return "scrypt${}${}${}${}${}".format(SCRYPT_N, SCRYPT_R, SCRYPT_P, auth.b64url_encode(salt), auth.b64url_encode(digest))


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=auth.b64url_decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=SCRYPT_MAXMEM,
            dklen=32,
        )
        return hmac.compare_digest(digest, auth.b64url_decode(expected))
    except (ValueError, TypeError, binascii.Error):
        return False


async def _hash_in_thread(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def _matches(password: str, stored: str) -> bool:
    return await asyncio.to_thread(verify_password, password, stored)


_dummy_hash: str | None = None


async def _burn_time(password: str) -> None:
    """Even lang rekenen als bij een echt wachtwoord, zodat de duur niets verraadt."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = await _hash_in_thread(secrets.token_urlsafe(8))
    await _matches(password, _dummy_hash)


def validate_username(value: Any) -> tuple[str, str | None]:
    username = str(value or "").strip()
    if not username:
        return username, tr("Vul een gebruikersnaam in.", "Enter a username.")
    if len(username) > MAX_USERNAME_LENGTH:
        return username, tr(
            f"Een gebruikersnaam is maximaal {MAX_USERNAME_LENGTH} tekens.",
            f"A username is at most {MAX_USERNAME_LENGTH} characters.",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in username):
        return username, tr("Een gebruikersnaam mag geen stuurtekens bevatten.", "A username cannot contain control characters.")
    return username, None


def validate_password(password: Any, username: str = "") -> str | None:
    if not isinstance(password, str) or not password:
        return tr("Vul een wachtwoord in.", "Enter a password.")
    if len(password) < MIN_PASSWORD_LENGTH:
        return tr(
            f"Kies een wachtwoord van minstens {MIN_PASSWORD_LENGTH} tekens.",
            f"Choose a password of at least {MIN_PASSWORD_LENGTH} characters.",
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        return tr(
            f"Een wachtwoord is maximaal {MAX_PASSWORD_LENGTH} tekens.",
            f"A password is at most {MAX_PASSWORD_LENGTH} characters.",
        )
    if len(set(password)) < 4:
        return tr(
            "Dit wachtwoord is te voorspelbaar. Gebruik meer verschillende tekens.",
            "This password is too predictable. Use more different characters.",
        )
    if username and len(username) >= 4 and username.casefold() in password.casefold():
        return tr("Zet je gebruikersnaam niet in je wachtwoord.", "Don't put your username in your password.")
    return None


async def _fetchone(sql: str, params: tuple[Any, ...] = ()) -> aiosqlite.Row | None:
    """`auth.fetchone` op een eigen, kortlevende verbinding."""
    async with auth.connect() as conn:
        return await auth.fetchone(conn, sql, params)


async def _execute(sql: str, params: tuple[Any, ...] = ()) -> int:
    """Een losse schrijfactie met commit. Geeft het aantal geraakte rijen."""
    async with auth.connect() as conn:
        cursor = await conn.execute(sql, params)
        await conn.commit()
        return cursor.rowcount


async def _stored_hash(user_id: str = OWNER_ID) -> str:
    row = await _fetchone("SELECT password_hash FROM password_credentials WHERE user_id = ?", (user_id,))
    return str(row["password_hash"]) if row else ""


async def _username_of(user_id: str = OWNER_ID) -> str:
    row = await _fetchone("SELECT username FROM users WHERE id = ?", (user_id,))
    return str(row["username"]) if row else ""


async def store_password(user_id: str, username: str, password: str) -> None:
    now = auth.utcnow().isoformat()
    password_hash = await _hash_in_thread(password)
    async with auth.connect() as conn:
        await conn.execute(
            """
            INSERT INTO users (id, username, created_at) VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET username = excluded.username
            """,
            (user_id, username, now),
        )
        await conn.execute(
            """
            INSERT INTO password_credentials (user_id, password_hash, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET password_hash = excluded.password_hash, updated_at = excluded.updated_at
            """,
            (user_id, password_hash, now),
        )
        await conn.commit()


async def _user_by_name(username: str) -> tuple[str, str] | None:
    """(id, wachtwoordhash) van de gebruiker met dit wachtwoord-login, zonder hoofdletters te onderscheiden."""
    wanted = username.casefold()
    async with (
        auth.connect() as conn,
        conn.execute("SELECT u.id, u.username, p.password_hash FROM users u JOIN password_credentials p ON p.user_id = u.id") as cursor,
    ):
        rows = await cursor.fetchall()
    for row in rows:
        if hmac.compare_digest(str(row["username"]).casefold().encode(), wanted.encode()):
            return str(row["id"]), str(row["password_hash"])
    return None


# --------------------------------------------------------------- begrenzing

# Controleren, wachtwoord of code nakijken en de poging tellen gebeurt onder een slot. Zonder slot komt een salvo
# gelijktijdige pogingen langs `locked_seconds()` voordat de eerste fout geteld is, en werkt een TOTP-code twee keer.
# Er is een werkproces, dus een asyncio.Lock geeft dezelfde volgorde als vroeger de threads met hun eigen verbinding.
# Een slot per event loop, zoals in http_client: elke test heeft een eigen loop.
_attempt_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def attempt_lock() -> asyncio.Lock:
    """Het slot rond een begrensde inlogpoging (ook voor factory_reset). Niet herintreedbaar: nooit genest nemen."""
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    lock: asyncio.Lock | None = _attempt_locks.get(loop)
    if lock is None:
        lock = _attempt_locks[loop] = asyncio.Lock()
    return lock


@dataclass(frozen=True)
class Limit:
    """Een teller voor mislukte pogingen: `maximum` binnen `ATTEMPT_WINDOW`, daarna `LOCK_DURATION` dicht."""

    key: str
    maximum: int


async def login_limits(user_id: str | None) -> list[Limit]:
    """De tellers voor een inlogpoging op het account `user_id` (None als de naam niet bestaat). De eerste is van de bezoeker
    zelf: die begint na een geslaagde poging opnieuw.

    Een browser waarop deze gebruiker eerder inlogde (`auth.device_id`) telt alleen voor zichzelf. Zo kan een ander, hoeveel
    pogingen hij ook doet, die browser niet buitensluiten, ook niet als de proxy iedereen hetzelfde adres geeft. Elke andere
    bezoeker telt per adres en met iedereen samen, het eigen netwerk apart van de rest: pogingen van buiten sluiten thuis
    niemand buiten."""
    device: str = await auth.device_id(user_id) if user_id else ""
    if device:
        return [Limit(f"apparaat:{device}", ATTEMPTS_PER_WINDOW)]
    everyone: str = "alle:eigen-netwerk" if forwarded.is_local_address(request.remote_addr) else "alle"
    return [Limit(f"ip:{forwarded.address_group(request.remote_addr)}", ATTEMPTS_PER_WINDOW), Limit(everyone, ATTEMPTS_PER_WINDOW_TOTAL)]


def user_limits(user_id: str) -> list[Limit]:
    """De teller voor een ingelogde gebruiker die zijn wachtwoord, code of passkey opnieuw geeft: van hem alleen."""
    return [Limit(f"gebruiker:{user_id}", ATTEMPTS_PER_WINDOW)]


async def locked_seconds(limits: list[Limit]) -> int:
    """Hoeveel seconden je nog moet wachten (0 = je mag proberen)."""
    now = auth.utcnow()
    remaining = 0
    async with auth.connect() as conn:
        for limit in limits:
            async with conn.execute("SELECT locked_until FROM login_attempts WHERE key = ?", (limit.key,)) as cursor:
                row = await cursor.fetchone()
            if row and row["locked_until"]:
                until = datetime.fromisoformat(row["locked_until"])
                remaining = max(remaining, int((until - now).total_seconds()) + 1)
    return max(0, remaining)


async def register_failure(limits: list[Limit]) -> None:
    now = auth.utcnow()
    async with auth.connect() as conn:
        # Lezen en schrijven in een transactie: een ander proces kan er geen telling tussen schuiven.
        await conn.execute("BEGIN IMMEDIATE")
        # Tellers waarvan het venster en de blokkade voorbij zijn, zeggen niets meer.
        await conn.execute(
            "DELETE FROM login_attempts WHERE window_start < ? AND (locked_until IS NULL OR locked_until < ?)",
            ((now - ATTEMPT_WINDOW).isoformat(), now.isoformat()),
        )
        for limit in limits:
            key = limit.key
            async with conn.execute("SELECT failures, window_start FROM login_attempts WHERE key = ?", (key,)) as cursor:
                row = await cursor.fetchone()
            failures, start = 0, now
            if row:
                start = datetime.fromisoformat(row["window_start"])
                failures = int(row["failures"])
                if now - start > ATTEMPT_WINDOW:
                    failures, start = 0, now
            failures += 1
            locked_until = (now + LOCK_DURATION).isoformat() if failures >= limit.maximum else None
            await conn.execute(
                """
                INSERT INTO login_attempts (key, failures, window_start, locked_until) VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET failures = excluded.failures,
                  window_start = excluded.window_start, locked_until = excluded.locked_until
                """,
                (key, failures, start.isoformat(), locked_until),
            )
        await conn.commit()


async def reset_failures(limits: list[Limit]) -> None:
    """Na een geslaagde poging telt alleen de eigen teller weer vanaf nul, niet die van iedereen samen."""
    await _execute("DELETE FROM login_attempts WHERE key = ?", (limits[0].key,))


async def too_many(limits: list[Limit]) -> Response:
    seconds = await locked_seconds(limits)
    minutes = max(1, (seconds + 59) // 60)
    response = jsonify(
        {
            "error": tr(
                f"Te veel mislukte pogingen. Probeer het over {minutes} {'minuut' if minutes == 1 else 'minuten'} opnieuw.",
                f"Too many failed attempts. Try again in {minutes} {'minute' if minutes == 1 else 'minutes'}.",
            ),
            "retryAfter": seconds,
        }
    )
    response.status_code = 429
    response.headers["Retry-After"] = str(seconds)
    return response


# -------------------------------------------------------------------- TOTP


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")  # 32 tekens, geen opvulling nodig


def _hotp(secret: bytes, counter: int) -> str:
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**TOTP_DIGITS)
    return str(value).zfill(TOTP_DIGITS)


def totp_code(secret_b32: str, at: float | None = None) -> str:
    counter = int((time.time() if at is None else at) // TOTP_PERIOD)
    return _hotp(base64.b32decode(secret_b32), counter)


def check_totp(secret_b32: str, code: str, last_counter: int = 0, at: float | None = None) -> int | None:
    """De stap van de geldige code, of None. Een stap die al gebruikt is (of ouder) telt niet meer."""
    code = "".join(str(code or "").split())
    if len(code) != TOTP_DIGITS or not code.isdigit():
        return None
    try:
        secret = base64.b32decode(secret_b32)
    except (binascii.Error, ValueError):
        return None
    now_counter = int((time.time() if at is None else at) // TOTP_PERIOD)
    for counter in range(now_counter - TOTP_WINDOW, now_counter + TOTP_WINDOW + 1):
        if counter > last_counter and hmac.compare_digest(_hotp(secret, counter), code):
            return counter
    return None


def otpauth_uri(secret_b32: str, account: str) -> str:
    issuer = auth.rp_name()
    label = quote(f"{issuer}:{account}", safe="")
    return f"otpauth://totp/{label}?secret={secret_b32}&issuer={quote(issuer, safe='')}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_PERIOD}"


async def _read_totp(user_id: str, confirmed: bool | None = None) -> dict[str, Any] | None:
    row = await _fetchone("SELECT * FROM mfa_totp WHERE user_id = ?", (user_id,))
    if not row:
        return None
    if confirmed is not None and bool(row["confirmed"]) != confirmed:
        return None
    try:
        secret = (await auth.secret_box()).decrypt(str(row["secret"]).encode("ascii")).decode("ascii")
    except Exception:  # noqa: BLE001 - sleutel veranderd: alleen herstelcodes werken nog
        secret = ""
    return {"secret": secret, "confirmed": bool(row["confirmed"]), "lastCounter": int(row["last_counter"])}


async def _save_last_counter(user_id: str, counter: int) -> None:
    await _execute("UPDATE mfa_totp SET last_counter = ? WHERE user_id = ?", (counter, user_id))


# -------------------------------------------------------------- herstelcodes


def _normalize_recovery(code: str) -> str:
    return "".join(ch for ch in str(code or "").upper() if ch.isalnum())


def _hash_recovery(code: str) -> str:
    return hashlib.sha256(_normalize_recovery(code).encode("ascii", "ignore")).hexdigest()


def new_recovery_codes() -> list[str]:
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(16))
        codes.append("-".join(raw[i : i + 4] for i in range(0, 16, 4)))
    return codes


async def _store_recovery_codes(user_id: str, codes: list[str]) -> None:
    now = auth.utcnow().isoformat()
    async with auth.connect() as conn:
        await conn.execute("DELETE FROM mfa_recovery_codes WHERE user_id = ?", (user_id,))
        await conn.executemany(
            "INSERT INTO mfa_recovery_codes (code_hash, user_id, created_at) VALUES (?, ?, ?)",
            [(_hash_recovery(code), user_id, now) for code in codes],
        )
        await conn.commit()


async def _use_recovery_code(user_id: str, code: str) -> bool:
    if len(_normalize_recovery(code)) != 16:
        return False
    deleted = await _execute(
        "DELETE FROM mfa_recovery_codes WHERE user_id = ? AND code_hash = ?",
        (user_id, _hash_recovery(code)),
    )
    return deleted == 1


# ------------------------------------------------------------ MFA-kaartje


async def _make_ticket(user_id: str) -> str:
    return jwt.encode(
        {
            "purpose": "mfa",
            "sub": user_id,
            "ep": await auth.session_epoch(user_id),
            "exp": auth.utcnow() + timedelta(seconds=MFA_TICKET_SECONDS),
        },
        await auth.signing_secret(),
        algorithm="HS256",
    )


async def _read_ticket(ticket: Any) -> str | None:
    """Het gebruikers-id waarvoor het kaartje is uitgegeven, of None als het ongeldig of verlopen is."""
    secret = await auth.signing_secret()
    try:
        payload = jwt.decode(str(ticket or ""), secret, algorithms=["HS256"])
    except Exception:  # noqa: BLE001
        return None
    user_id = str(payload.get("sub") or "")
    if payload.get("purpose") != "mfa" or not user_id or int(payload.get("ep") or 0) != await auth.session_epoch(user_id):
        return None
    return user_id


# --------------------------------------------------------------------- routes

# Een foutantwoord van een route: (JSON, status), of een Response met eigen headers (zoals de 429).
ErrorReply = tuple[Response, int] | Response


def _json_error(message: str, status: int) -> tuple[Response, int]:
    return jsonify({"error": message}), status


async def session_response(user_id: str, payload: dict[str, Any] | None = None) -> Response:
    username = await _username_of(user_id) or "admin"
    token = await auth.create_token(user_id, username)
    return await auth.cookie_response({"status": "ok", "username": username, **(payload or {})}, token)


async def _needs_session() -> ErrorReply | None:
    """None als het mag; anders het 401-antwoord."""
    # Op een nieuwe installatie (nog geen inlogmethode) is er geen sessie om te vragen.
    if await auth.auth_required() and await auth.credentials_exist() and not await auth.current_user():
        return _json_error(tr("Log eerst in.", "Log in first."), 401)
    return None


async def reauthenticate(user_id: str, body: dict[str, Any]) -> ErrorReply | None:
    """Vraagt een ingelogde gebruiker om nog eens te bewijzen wie hij is: wachtwoord (`password`) en, bij
    tweestapsverificatie, ook de code (`code`, of een herstelcode). None als het klopt; anders het foutantwoord.
    Mislukte pogingen tellen voor deze gebruiker alleen (`user_limits`)."""
    if not await auth.password_configured(user_id):
        return _json_error(tr("Er is geen wachtwoord ingesteld.", "No password is set."), 400)
    limits = user_limits(user_id)
    async with attempt_lock():
        if await locked_seconds(limits):
            return await too_many(limits)
        if not await _matches(str(body.get("password") or ""), await _stored_hash(user_id)):
            await register_failure(limits)
            return _json_error(tr("Het wachtwoord klopt niet.", "The password is incorrect."), 403)
        if await auth.mfa_enabled(user_id):
            code = str(body.get("code") or "").strip()
            if not code:
                return jsonify(
                    {
                        "error": tr("Vul ook de code uit je authenticator-app in.", "Also enter the code from your authenticator app."),
                        "mfaRequired": True,
                    }
                ), 400
            record = await _read_totp(user_id, confirmed=True)
            counter = check_totp(record["secret"], code, record["lastCounter"]) if record and record["secret"] else None
            if counter is not None:
                await _save_last_counter(user_id, counter)
            elif not await _use_recovery_code(user_id, code):
                await register_failure(limits)
                return _json_error(tr("Deze code klopt niet.", "This code is incorrect."), 403)
        await reset_failures(limits)
    return None


async def check_passkey(user_id: str, credential: Any, take_challenge: Callable[[], Awaitable[bytes | None]]) -> ErrorReply | None:
    """None als een passkey van deze ingelogde gebruiker de uitdaging goed ondertekende, anders het foutantwoord.

    `take_challenge` geeft de uitdaging, een keer. Onder hetzelfde slot als inloggen: gelijktijdige pogingen tellen een voor een
    mee voor de begrenzing."""
    credential = credential if isinstance(credential, dict) else {}
    limits = user_limits(user_id)
    async with attempt_lock():
        if await locked_seconds(limits):
            return await too_many(limits)
        challenge = await take_challenge()
        if not challenge:
            return _json_error(tr("Deze bevestiging is verlopen. Probeer het opnieuw.", "This confirmation has expired. Try again."), 400)
        stored = await _fetchone(
            "SELECT public_key FROM passkey_credentials WHERE id = ? AND user_id = ?", (str(credential.get("id") or ""), user_id)
        )
        try:
            if not stored:
                raise ValueError("Unknown credential")
            # De webauthn-controle is rekenwerk: in een thread, met een kopie van de context (voor `request`).
            await auth.check_assertion(credential, challenge, bytes(stored["public_key"]))
        except Exception:  # noqa: BLE001 - elke afwijking in de ondertekening is een mislukte bevestiging
            await register_failure(limits)
            return _json_error(tr("De passkey is niet geaccepteerd.", "The passkey was not accepted."), 403)
        await reset_failures(limits)
    return None


async def confirm_identity(confirm: Any) -> ErrorReply | None:
    """Voor een ingelogde gebruiker die een manier om in te loggen toevoegt: None als hij net inlogde of met `confirm` bewijst wie
    hij is (`{password, code}` of `{credential}` van een passkey die hij al heeft), anders het foutantwoord.

    Zonder sessie (de eerste start, of een installatie zonder inlog) valt er niets te bevestigen. Wie geen wachtwoord of passkey
    heeft (alleen OIDC) logt opnieuw in; een account zonder enige manier om in te loggen houden we niet tegen."""
    user = await auth.current_user()
    if not user or not await auth.auth_required() or await auth.recently_signed_in():
        return None
    uid = user["id"]
    methods = {
        "password": await auth.password_configured(uid),
        "mfa": await auth.mfa_enabled(uid),
        "passkey": await auth.passkey_count(uid) > 0,
    }
    if not (methods["password"] or methods["passkey"]):
        if not await _count_oidc(uid):
            return None
        return _json_error(
            tr("Log eerst uit en opnieuw in. Daarna kan dit 10 minuten lang.", "Sign out and in again first. You then have 10 minutes to do this."),
            403,
        )
    if not isinstance(confirm, dict) or not (confirm.get("password") or confirm.get("credential")):
        return jsonify(
            {
                "error": tr("Bevestig eerst dat jij het bent.", "First confirm that it is you."),
                "confirmRequired": True,
                "methods": methods,
            }
        ), 403
    if not confirm.get("credential"):
        return await reauthenticate(uid, confirm)

    async def take_challenge() -> bytes | None:
        challenge = await auth.answered_challenge(f"confirm:{uid}", confirm["credential"])
        return challenge if challenge and await auth.use_challenge(challenge) else None

    return await check_passkey(uid, confirm["credential"], take_challenge)


async def _count_oidc(user_id: str) -> bool:
    return await _fetchone("SELECT 1 FROM oidc_identities WHERE user_id = ?", (user_id,)) is not None


def register_routes(app: Quart) -> None:
    @app.post("/api/auth/open")
    async def auth_open():
        """Bewust zonder inloggen verder; alleen op een nieuwe installatie, en alleen met bevestiging."""
        from . import first_run, onboarding

        body = await request_body.json_object()
        if not auth.auth_enabled():
            return _json_error(
                tr("Inloggen staat al uit via de omgevingsvariabelen.", "Login is already turned off through the environment variables."), 400
            )
        if await auth.credentials_exist():
            return _json_error(tr("Er is al een manier om in te loggen ingesteld.", "A way to log in is already set up."), 409)
        if body.get("confirm") is not True:
            return _json_error(tr("Bevestig dat je zonder beveiliging verder wilt.", "Confirm that you want to continue without security."), 400)
        if refused := await first_run.refuse(body):
            return refused
        await onboarding.begin()
        await auth.set_setting(auth.SETTING_AUTH_MODE, "none")
        await first_run.finish()
        return jsonify({"status": "ok"})

    @app.post("/api/auth/password")
    async def password_set():
        """Eerste wachtwoord (nieuwe installatie), of wachtwoord wijzigen/toevoegen als je bent ingelogd."""
        from . import first_run, onboarding

        if not auth.auth_enabled():
            return _json_error(tr("Inloggen staat uit via de omgevingsvariabelen.", "Login is turned off through the environment variables."), 400)
        denied = await _needs_session()
        if denied:
            return denied
        body = await request_body.json_object()
        if refused := await first_run.refuse(body):
            return refused
        uid = await auth.acting_user_id()
        own_name = await _username_of(uid)
        # Alleen de eigenaar kan zijn naam wijzigen; een gewone gebruiker houdt de naam uit de uitnodiging.
        wanted = body.get("username") if uid == OWNER_ID else None
        username, problem = validate_username(wanted or own_name or "admin")
        password = body.get("password")
        problem = problem or validate_password(password, username)
        if not problem and username.casefold() != own_name.casefold():
            from . import users

            if await users.username_taken(username, except_id=uid):
                problem = tr("Deze naam is al in gebruik.", "This name is already taken.")
        if problem:
            return _json_error(problem, 400)

        replacing = await auth.password_configured(uid)
        if replacing:
            limits = user_limits(uid)
            async with attempt_lock():
                if await locked_seconds(limits):
                    return await too_many(limits)
                if not await _matches(str(body.get("currentPassword") or ""), await _stored_hash(uid)):
                    await register_failure(limits)
                    return _json_error(tr("Het huidige wachtwoord klopt niet.", "The current password is incorrect."), 403)
                await reset_failures(limits)
        elif refused := await confirm_identity(body.get("confirm")):  # een wachtwoord naast een passkey of OIDC
            return refused

        if uid == OWNER_ID:
            await onboarding.begin()
        await store_password(uid, username, password)
        if uid == OWNER_ID:
            await auth.set_setting(auth.SETTING_AUTH_MODE, "password" if await auth.passkey_count() == 0 else "")
            await first_run.finish()
        if replacing:
            await auth.bump_session_epoch(uid)  # andere apparaten van deze gebruiker moeten opnieuw inloggen
        return await session_response(uid, {"replaced": replacing})

    @app.post("/api/auth/password/login")
    async def password_login():
        if not await auth.auth_required() or not await auth.password_configured():
            return _json_error(tr("Inloggen met een wachtwoord is niet ingesteld.", "Password login is not set up."), 400)
        body = await request_body.json_object()
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        async with attempt_lock():
            found = await _user_by_name(username) if username else None
            limits = await login_limits(found[0] if found else None)
            if await locked_seconds(limits):
                return await too_many(limits)
            matches = False
            if len(password) <= MAX_PASSWORD_LENGTH:  # geen scrypt over een absurd lang wachtwoord
                if found:
                    matches = await _matches(password, found[1])
                else:
                    await _burn_time(password)
            if not matches:
                await register_failure(limits)
                return _json_error(tr("Gebruikersnaam of wachtwoord klopt niet.", "Username or password is incorrect."), 401)
            mfa = await auth.mfa_enabled(found[0])
            if not mfa:
                await reset_failures(limits)
        if mfa:
            return jsonify({"status": "mfa", "mfaRequired": True, "ticket": await _make_ticket(found[0])})
        return await session_response(found[0])

    @app.post("/api/auth/password/mfa")
    async def password_mfa():
        body = await request_body.json_object()
        async with attempt_lock():
            uid = await _read_ticket(body.get("ticket"))
            limits = await login_limits(uid)
            if await locked_seconds(limits):
                return await too_many(limits)
            if not uid or not await auth.mfa_enabled(uid):
                return _json_error(
                    tr(
                        "Deze inlogpoging is verlopen. Log opnieuw in met je wachtwoord.",
                        "This login attempt has expired. Log in again with your password.",
                    ),
                    401,
                )
            code = str(body.get("code") or "")
            # Lezen, controleren en de stap bewaren onder het slot: anders werkt dezelfde code twee keer.
            record = await _read_totp(uid, confirmed=True)
            counter = check_totp(record["secret"], code, record["lastCounter"]) if record and record["secret"] else None
            if counter is not None:
                await _save_last_counter(uid, counter)
            elif not await _use_recovery_code(uid, code):
                await register_failure(limits)
                return _json_error(tr("Deze code klopt niet.", "This code is incorrect."), 401)
            await reset_failures(limits)
        return await session_response(uid, {"recoveryCodesLeft": await auth.recovery_codes_left(uid)})

    @app.post("/api/auth/mfa/start")
    async def mfa_start():
        denied = await _needs_session()
        if denied:
            return denied
        uid = await auth.acting_user_id()
        if not await auth.password_configured(uid):
            return _json_error(tr("Stel eerst een wachtwoord in.", "Set a password first."), 400)
        if await auth.mfa_enabled(uid):
            return _json_error(tr("Tweestapsverificatie staat al aan.", "Two-step verification is already on."), 409)
        secret = new_totp_secret()
        encrypted = (await auth.secret_box()).encrypt(secret.encode("ascii")).decode("ascii")
        async with auth.connect() as conn:
            await conn.execute(
                """
                INSERT INTO mfa_totp (user_id, secret, confirmed, last_counter, created_at) VALUES (?, ?, 0, 0, ?)
                ON CONFLICT(user_id) DO UPDATE SET secret = excluded.secret, confirmed = 0, last_counter = 0,
                  created_at = excluded.created_at
                """,
                (uid, encrypted, auth.utcnow().isoformat()),
            )
            await conn.commit()
        account = await _username_of(uid) or "admin"
        return jsonify(
            {
                "secret": " ".join(secret[i : i + 4] for i in range(0, len(secret), 4)),
                "otpauthUri": otpauth_uri(secret, account),
                "issuer": auth.rp_name(),
                "account": account,
                "digits": TOTP_DIGITS,
                "period": TOTP_PERIOD,
            }
        )

    @app.post("/api/auth/mfa/confirm")
    async def mfa_confirm():
        denied = await _needs_session()
        if denied:
            return denied
        body = await request_body.json_object()
        uid = await auth.acting_user_id()
        limits = user_limits(uid)
        async with attempt_lock():
            if await locked_seconds(limits):
                return await too_many(limits)
            pending = await _read_totp(uid, confirmed=False)
            if not pending or not pending["secret"]:
                return _json_error(
                    tr(
                        "Begin opnieuw met het instellen van tweestapsverificatie.",
                        "Start setting up two-step verification again.",
                    ),
                    400,
                )
            counter = check_totp(pending["secret"], str(body.get("code") or ""))
            if counter is None:
                await register_failure(limits)
                return _json_error(
                    tr(
                        "Deze code klopt niet. Controleer de tijd op je telefoon en probeer het opnieuw.",
                        "This code is incorrect. Check the time on your phone and try again.",
                    ),
                    400,
                )
            await reset_failures(limits)
            codes = new_recovery_codes()
            await _store_recovery_codes(uid, codes)
            await _execute("UPDATE mfa_totp SET confirmed = 1, last_counter = ? WHERE user_id = ?", (counter, uid))
        await auth.bump_session_epoch(uid)
        return await session_response(uid, {"recoveryCodes": codes})

    async def _check_current_password(uid: str, body: dict[str, Any]) -> ErrorReply | None:
        if not await auth.password_configured(uid):
            return _json_error(tr("Er is geen wachtwoord ingesteld.", "No password is set."), 400)
        limits = user_limits(uid)
        async with attempt_lock():
            if await locked_seconds(limits):
                return await too_many(limits)
            if not await _matches(str(body.get("password") or ""), await _stored_hash(uid)):
                await register_failure(limits)
                return _json_error(tr("Het wachtwoord klopt niet.", "The password is incorrect."), 403)
            await reset_failures(limits)
        return None

    @app.post("/api/auth/mfa/disable")
    async def mfa_disable():
        denied = await _needs_session()
        if denied:
            return denied
        uid = await auth.acting_user_id()
        wrong = await _check_current_password(uid, await request_body.json_object())
        if wrong:
            return wrong
        async with auth.connect() as conn:
            await conn.execute("DELETE FROM mfa_totp WHERE user_id = ?", (uid,))
            await conn.execute("DELETE FROM mfa_recovery_codes WHERE user_id = ?", (uid,))
            await conn.commit()
        await auth.bump_session_epoch(uid)
        return await session_response(uid)

    @app.post("/api/auth/mfa/recovery")
    async def mfa_recovery():
        denied = await _needs_session()
        if denied:
            return denied
        uid = await auth.acting_user_id()
        if not await auth.mfa_enabled(uid):
            return _json_error(tr("Tweestapsverificatie staat niet aan.", "Two-step verification is not on."), 400)
        wrong = await _check_current_password(uid, await request_body.json_object())
        if wrong:
            return wrong
        codes = new_recovery_codes()
        await _store_recovery_codes(uid, codes)
        return jsonify({"recoveryCodes": codes})
