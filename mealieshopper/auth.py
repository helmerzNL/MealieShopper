from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import jwt
from cryptography.fernet import Fernet, InvalidToken
from quart import Quart, g, jsonify, make_response, request
from webauthn import verify_authentication_response, verify_registration_response
from webauthn.helpers.cose import COSEAlgorithmIdentifier

from . import https_policy, readers, request_body, secret_file, telemetry
from .i18n import tr

OWNER_ID = "owner"  # de eerste gebruiker is de beheerder; alle anderen zijn gewone gebruikers
SESSION_COOKIE_NAME = "ms_session"
SESSION_DAYS_DEFAULT = 90
# Een sessie (cookie) die ouder is dan dit krijgt bij de eerstvolgende aanvraag een verse cookie: wie de app gebruikt blijft
# ingelogd, wie `MEALIESHOPPER_SESSION_DAYS` dagen wegblijft logt opnieuw in.
SESSION_RENEW_AFTER_SECONDS = 24 * 60 * 60
# Hoe lang een sessie hooguit verlengd wordt, gerekend vanaf de inlog (`auth_time`): daarna log je hoe dan ook opnieuw in.
SESSION_ABSOLUTE_SECONDS = 365 * 24 * 60 * 60
# Zo lang na het inloggen vraagt een nieuwe manier om in te loggen (een passkey erbij) geen extra bevestiging.
RECENT_SIGN_IN_SECONDS = 10 * 60
# De cookie waaraan de app een browser herkent waarop een gebruiker eerder inlogde, een per gebruiker (`device_id`). Geen sessie:
# hij geeft alleen een eigen teller voor mislukte inlogpogingen (auth_password.py).
DEVICE_COOKIE_PREFIX = "ms_device_"
DEVICE_COOKIE_PATH = "/api/auth"
DEVICE_SECONDS = 365 * 24 * 60 * 60
CHALLENGE_SECONDS = 5 * 60
_INITIALIZED = False
BUSY_SECONDS: float = 30.0  # zo lang wacht een verbinding op het slot van een andere schrijver (sqlite3 zelf: 5 s)
MMAP_MB_DEFAULT: int = 1024  # zie `mmap_bytes`
log: logging.Logger = logging.getLogger(__name__)


def mmap_bytes() -> int:
    """Hoeveel van de database elke verbinding via mmap leest (`PRAGMA mmap_size`): `MEALIESHOPPER_SQLITE_MMAP_MB` megabyte,
    standaard `MMAP_MB_DEFAULT`, en 0 (of minder) zet het uit. Een waarde die geen getal is, geeft de standaard.

    Zonder mmap haalt SQLite elke pagina van 4 KB met een eigen leesopdracht op. Op de server staat de database op ZFS met
    records van 128 KB, en daar kostte een scan van `offer_history` in de container 290 ms, met mmap 80 ms (17-11-2026). De
    pagina's staan dan in de page cache van het systeem, die alle verbindingen delen, in plaats van in een kleine cache per
    verbinding. Schrijven gaat zoals altijd via de WAL."""
    raw: str = os.environ.get("MEALIESHOPPER_SQLITE_MMAP_MB", "").strip()
    try:
        megabytes: int = int(raw) if raw else MMAP_MB_DEFAULT
    except ValueError:
        megabytes = MMAP_MB_DEFAULT
    return max(megabytes, 0) * 1024 * 1024


# De schema's die dit proces al aanmaakte, per database-pad: elke module maakt haar tabellen, indexen en migraties een keer per
# proces, niet bij elke verbinding. `forget_runtime_state` wist het, zodat een nieuwe database na een fabrieksreset het schema
# weer krijgt. Twee coroutines die tegelijk de eerste zijn, draaien de opzet allebei: die is `IF NOT EXISTS` en de migraties
# controleren zelf nog eens achter een schrijfslot.
_SCHEMAS_READY: set[tuple[str, str]] = set()
# Wat andere modules uit de gegevens afleiden en in het geheugen bewaren (de catalogus van de prijzen, de lijst van /api/offers),
# als functie die het wist. `forget_cached_data` roept ze aan na het terugzetten van een back-up en na een fabrieksreset.
_DATA_CACHES: list[Callable[[], None]] = []


def auth_enabled() -> bool:
    return os.environ.get("PASSKEY_AUTH_ENABLED", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


# (MEALIESHOPPER_DATA_DIR, de werkmap bij een relatief pad) -> de map, absoluut en zonder symlinks (`data_dir`).
_DATA_DIRS: dict[tuple[str, str], Path] = {}
DATA_DIRS_KEPT: int = 64  # de tests zetten elke test een eigen map: daarna begint het register opnieuw


def data_dir() -> Path:
    """De map met de gegevens (MEALIESHOPPER_DATA_DIR, anders `data`), absoluut en zonder symlinks.

    Een keer opgezocht per waarde van de variabele: `Path.resolve` doet een lstat per deel van het pad, en elke systeemaanroep
    laat de GIL los. Rekent er een andere thread, dan krijgt de event loop hem pas na het wisselinterval (5 ms) terug: onder
    belasting kostte elke lstat 5 tot 19 ms, een `data_dir` 24 tot 63 ms, en een paar verbindingen na elkaar een stilstand van
    105 tot 204 ms (taak 9c). De sleutel is de tekst van de variabele, zodat een test die hem verandert meteen een andere map
    krijgt, en bij een relatief pad ook de werkmap."""
    raw: str = os.environ.get("MEALIESHOPPER_DATA_DIR", "data")
    key: tuple[str, str] = (raw, "" if os.path.isabs(raw) else os.getcwd())
    found: Path | None = _DATA_DIRS.get(key)
    if found is None:
        if len(_DATA_DIRS) >= DATA_DIRS_KEPT:
            _DATA_DIRS.clear()
        found = _DATA_DIRS[key] = Path(raw).resolve()
    return found


# De data-mappen die `ensure_data_dir` al aanmaakte (of die er al waren). Leeg na `forget_runtime_state`.
_DIRS_MADE: set[Path] = set()


def ensure_data_dir() -> Path:
    """De data-map (`data_dir`), aangemaakt als hij er nog niet was. Een keer per pad: `mkdir` met `exist_ok` doet een mkdir en
    een stat, twee systeemaanroepen op de event loop bij elke verbinding (het konvooi van loop_guard.py)."""
    folder: Path = data_dir()
    if folder not in _DIRS_MADE:
        folder.mkdir(parents=True, exist_ok=True)
        _DIRS_MADE.add(folder)
    return folder


def session_max_age_seconds() -> int:
    """Hoe lang een sessie duurt: `MEALIESHOPPER_SESSION_DAYS` dagen, standaard 90. Tot 4.10.2 was dat een vaste dag,
    zonder verlenging: wie de app elke dag gebruikte, logde elke dag opnieuw in."""
    raw: str = os.environ.get("MEALIESHOPPER_SESSION_DAYS", "").strip()
    days: int = int(raw) if raw.isdigit() else 0
    return (days or SESSION_DAYS_DEFAULT) * 24 * 60 * 60


def db_path() -> Path:
    return data_dir() / "auth.sqlite3"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    value += "=" * ((4 - len(value) % 4) % 4)
    return base64.urlsafe_b64decode(value.encode("ascii"))


def make_challenge() -> bytes:
    return secrets.token_bytes(32)


_master_secrets: dict[str, str] = {}
SECRET_FILE = "secret.key"
SECRET_RETRY_SECONDS: float = 0.1  # zo lang wachten we tussen twee pogingen op een `secret.key` die een andere werker schrijft


async def master_secret() -> str:
    """Het geheim waaruit zowel de sessiesleutel als de sleutel voor opgeslagen gegevens volgt.

    Is MEALIESHOPPER_AUTH_SECRET (of JWT_SECRET) ingesteld, dan die: de sleutel staat dan niet bij de
    database op schijf. Anders maakt de app zelf een willekeurig geheim en bewaart dat eenmalig in de
    data-map (`secret.key`, alleen leesbaar voor de eigenaar). Dat bestand hoort bij een back-up van de
    data-map: zonder dat bestand zijn de opgeslagen koppelingen en sessies onleesbaar.
    """
    configured = os.environ.get("MEALIESHOPPER_AUTH_SECRET") or os.environ.get("JWT_SECRET")
    if configured and configured.strip():
        return configured.strip()
    path = data_dir() / SECRET_FILE
    cached = _master_secrets.get(str(path))
    if cached:
        return cached
    secret = await _read_secret_file(path)
    if not secret:
        data_dir().mkdir(parents=True, exist_ok=True)
        secret = secrets.token_hex(32)
        if not await asyncio.to_thread(secret_file.create, path, secret):  # een andere werker was ons voor
            secret = await _read_secret_file(path, wait=True)
    else:
        secret_file.tighten(path)
    if len(secret) < 32:
        raise RuntimeError(
            f"{path} is onleesbaar of onvolledig. Herstel het bestand uit een back-up; zonder dat bestand "
            "moet je Mealie en Albert Heijn opnieuw koppelen (verwijder het bestand dan en start opnieuw)."
        )
    _master_secrets[str(path)] = secret
    return secret


async def _read_secret_file(path: Path, wait: bool = False) -> str:
    """De inhoud van het geheim, of "". Een andere werker kan hem net aanmaken: wacht dan even op de inhoud, zonder de
    event loop vast te houden."""
    for _ in range(20 if wait else 1):
        try:
            text = path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return ""
        if len(text) >= 32:
            return text
        await asyncio.sleep(SECRET_RETRY_SECONDS)
    return text


async def _derive(purpose: str) -> bytes:
    return hashlib.sha256(f"mealieshopper:{purpose}:{await master_secret()}".encode()).digest()


async def signing_secret() -> str:
    """Sleutel waarmee sessies worden ondertekend."""
    return (await _derive("sessions")).hex()


def rp_id() -> str:
    configured = os.environ.get("RP_ID", "").strip()
    if configured:
        return configured
    return request.host.split(":", 1)[0] if request else "localhost"


def rp_name() -> str:
    return os.environ.get("RP_NAME", "MealieShopper").strip() or "MealieShopper"


def request_origin() -> str:
    origin = (request.headers.get("Origin") or "").strip().rstrip("/")
    if origin:
        return origin
    scheme = request.headers.get("X-Forwarded-Proto") or request.scheme or "http"
    host = request.headers.get("X-Forwarded-Host") or request.host
    return f"{scheme}://{host}".rstrip("/")


def rp_origins() -> list[str]:
    configured = os.environ.get("RP_ORIGINS") or os.environ.get("RP_ORIGIN") or ""
    origins = [item.strip().rstrip("/") for item in configured.split(",") if item.strip()]
    return origins or [request_origin()]


def request_is_secure() -> bool:
    forwarded_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
    if forwarded_proto:
        return forwarded_proto == "https"
    return request.is_secure or request_origin().startswith("https://")


@asynccontextmanager
async def connect(*, uri: bool = False) -> AsyncIterator[aiosqlite.Connection]:
    """Een kortlevende aiosqlite-verbinding, een per bewerking. Sluit bij het verlaten, maar commit niet.

    Wie schrijft, eindigt dus zelf met `await conn.commit()`. De rijen zijn `sqlite3.Row` (`aiosqlite.Row` is
    dezelfde klasse): `row["key"]` en `row[0]` werken allebei.
    """
    ensure_data_dir()
    opened: float = time.perf_counter()
    async with aiosqlite.connect(db_path(), timeout=BUSY_SECONDS, uri=uri) as conn:
        await _map(conn)  # voor `watch`: de telling van de queries per aanvraag blijft die van de aanvraag zelf
        telemetry.watch(conn, opened)  # doet niets zonder MEALIESHOPPER_TELEMETRY
        conn.row_factory = aiosqlite.Row
        yield conn


async def _map(conn: aiosqlite.Connection) -> None:
    """Zet `PRAGMA mmap_size` op `mmap_bytes` voor deze verbinding."""
    async with conn.execute(f"PRAGMA mmap_size = {mmap_bytes()}"):
        pass


async def _open_reader(path: str) -> aiosqlite.Connection:
    """Een nieuwe verbinding voor `readers`: alleen-lezen (`PRAGMA query_only`), zodat een schrijfopdracht via `read` faalt."""
    opened: float = time.perf_counter()
    conn: aiosqlite.Connection = await aiosqlite.connect(path, timeout=BUSY_SECONDS)
    try:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("PRAGMA query_only = ON"):
            pass
        await _map(conn)
    except BaseException:
        await conn.close()
        raise
    telemetry.watch_each(conn, opened)  # een bewerking telt voor de aanvraag die op dat moment leest
    return conn


@asynccontextmanager
async def read() -> AsyncIterator[readers.Reader]:
    """Een open leesverbinding uit `readers`, voor een paar korte SELECTs per aanvraag (de sessie, de instellingen): geen
    nieuwe thread per lezing (readers.py, het konvooi van loop_guard.py). Je krijgt een `readers.Reader` met alleen `fetchone`
    en `fetchall` (ook via `fetchone(reader, ...)` hieronder): die sluiten hun cursor, en een open cursor of transactie liet de
    volgende lener een oude stand van de WAL zien. Schrijven gaat met `connect`, en niet binnen een `read`: een tweede `read`
    daarbinnen geeft een `RuntimeError`."""
    ensure_data_dir()
    async with readers.borrow(str(db_path()), _open_reader) as reader:
        yield reader


async def close_readers() -> None:
    """Sluit de open leesverbindingen van deze loop en wacht tot ze dicht zijn, een uitgeleende hooguit `readers.RETURN_SECONDS`:
    voor wie daarna het databasebestand weghaalt (de fabrieksreset). Een verbinding met het weggehaalde bestand zou bij het
    sluiten de WAL van een nieuw bestand kunnen wissen."""
    await readers.close_running_loop()


async def ensure_schema(conn: aiosqlite.Connection, name: str, setup: str | Callable[[aiosqlite.Connection], Awaitable[None]]) -> None:
    """Draai `setup` (een SQL-script, of een coroutine met het schema en de migraties van `name`) een keer per proces en database.

    Voor de `_connect` van elke module: DDL per verzoek kost tijd (en op een server als Postgres neemt elke CREATE een slot), en
    het resultaat verandert nooit tot het proces of de database opnieuw begint. Mislukt de opzet, dan blijft hij open voor de
    volgende verbinding. Wat per verbinding moet (`PRAGMA foreign_keys`, `create_function`) hoort niet in `setup`."""
    key: tuple[str, str] = (str(db_path()), name)
    if key in _SCHEMAS_READY:
        return
    if isinstance(setup, str):
        await conn.executescript(setup)
    else:
        await setup(conn)
    _SCHEMAS_READY.add(key)


def schema_ready(name: str) -> bool:
    """Of `ensure_schema` het schema van `name` in dit proces al op deze database zette: dan kan een lezer (`read`) meteen."""
    return (str(db_path()), name) in _SCHEMAS_READY


async def fetchone(conn: aiosqlite.Connection | readers.Reader, sql: str, params: tuple[Any, ...] = ()) -> aiosqlite.Row | None:
    """De eerste rij van `sql` op `conn` (een verbinding, of een lezer van `read`), of None. Gedeeld door elke module met een
    eigen tabel."""
    if isinstance(conn, readers.Reader):
        return await conn.fetchone(sql, params)
    async with conn.execute(sql, params) as cursor:
        return await cursor.fetchone()


# Het schema van auth.sqlite3, voor init_db. Alles met IF NOT EXISTS: veilig om opnieuw te draaien.
_SCHEMA: str = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  username TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS passkey_credentials (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  public_key BLOB NOT NULL,
  sign_count INTEGER NOT NULL DEFAULT 0,
  credential_name TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_used_at TEXT,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS auth_challenges (
  key TEXT PRIMARY KEY,
  challenge BLOB NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS revoked_sessions (
  sid TEXT PRIMARY KEY,
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS password_credentials (
  user_id TEXT PRIMARY KEY,
  password_hash TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mfa_totp (
  user_id TEXT PRIMARY KEY,
  secret TEXT NOT NULL,
  confirmed INTEGER NOT NULL DEFAULT 0,
  last_counter INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS mfa_recovery_codes (
  code_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS login_attempts (
  key TEXT PRIMARY KEY,
  failures INTEGER NOT NULL DEFAULT 0,
  window_start TEXT NOT NULL,
  locked_until TEXT
);

CREATE TABLE IF NOT EXISTS invites (
  id TEXT PRIMARY KEY,
  token_hash TEXT NOT NULL UNIQUE,
  user_id TEXT NOT NULL,
  username TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS passkey_credentials_user ON passkey_credentials (user_id);
CREATE INDEX IF NOT EXISTS mfa_recovery_codes_user ON mfa_recovery_codes (user_id);

CREATE TABLE IF NOT EXISTS oidc_identities (
  issuer TEXT NOT NULL,
  subject TEXT NOT NULL,
  user_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (issuer, subject),
  UNIQUE (user_id, issuer),
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS oidc_flows (
  state_hash TEXT PRIMARY KEY,
  nonce_hash TEXT NOT NULL,
  binding_hash TEXT NOT NULL,
  verifier TEXT NOT NULL,
  config_hash TEXT NOT NULL,
  mode TEXT NOT NULL CHECK (mode IN ('login', 'link')),
  user_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  epoch INTEGER NOT NULL,
  redirect_uri TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS oidc_flows_expires ON oidc_flows (expires_at);
CREATE INDEX IF NOT EXISTS oidc_flows_user ON oidc_flows (user_id);
"""


async def init_db() -> None:
    """Het schema en de migratie, met de vlag `_INITIALIZED`. Draait bij het starten (`before_serving`), anders een keer
    via `ensure_db`, nooit per verzoek."""
    global _INITIALIZED
    async with connect() as conn:
        await _set_journal_mode(conn)
        await conn.executescript(_SCHEMA)
        await _migrate(conn)
    _INITIALIZED = True


def wal_enabled() -> bool:
    return os.environ.get("MEALIESHOPPER_SQLITE_WAL", "true").strip().lower() not in {"0", "false", "no", "off"}


async def _set_journal_mode(conn: aiosqlite.Connection) -> None:
    """Zet de database in WAL (of terug in `delete` met `MEALIESHOPPER_SQLITE_WAL=false`). De keuze staat in het bestand en geldt
    daarna voor elke verbinding, ook die van een tweede proces.

    Zonder WAL houdt een schrijver elke lezer tegen en omgekeerd: een pagina wachtte op de nachtelijke synchronisatie of op
    een auditregel, en wie te lang wachtte kreeg `database is locked`. Met WAL lezen en schrijven ze naast elkaar. Lukt het
    wisselen niet (een andere verbinding is bezig, of het bestandssysteem kan het niet), dan blijft de database zoals ze was."""
    wanted: str = "wal" if wal_enabled() else "delete"
    try:
        row = await fetchone(conn, "PRAGMA journal_mode")
        if row is not None and str(row[0]).lower() == wanted:
            return
        row = await fetchone(conn, f"PRAGMA journal_mode = {wanted}")
        if row is None or str(row[0]).lower() != wanted:
            log.warning("De database blijft in journal_mode %s: %s kan hier niet", row[0] if row else "?", wanted)
    except sqlite3.Error:
        log.warning("Kon journal_mode %s niet instellen", wanted, exc_info=True)


async def _has_session_epoch(conn: aiosqlite.Connection) -> bool:
    rows = await conn.execute_fetchall("PRAGMA table_info(users)")
    return any(row["name"] == "session_epoch" for row in rows)


async def _migrate(conn: aiosqlite.Connection) -> None:
    """Elke gebruiker krijgt een eigen teller: een nieuw wachtwoord logt alleen die gebruiker overal uit.

    Twee werkers kunnen tegelijk de eerste zijn: de tweede controle staat daarom achter een schrijfslot (BEGIN
    IMMEDIATE). Wie als tweede komt, wacht op de eerste en ziet de kolom dan al staan."""
    if await _has_session_epoch(conn):
        return
    await conn.execute("BEGIN IMMEDIATE")
    try:
        if not await _has_session_epoch(conn):
            await conn.execute("ALTER TABLE users ADD COLUMN session_epoch INTEGER NOT NULL DEFAULT 0")
            row = await fetchone(conn, "SELECT value FROM app_settings WHERE key = ?", (SETTING_SESSION_EPOCH,))
            try:
                epoch = int(row["value"]) if row else 0
            except (TypeError, ValueError):
                epoch = 0
            await conn.execute("UPDATE users SET session_epoch = ?", (epoch,))
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise


# Een slot per event loop, zoals in http_client: elke test heeft een eigen loop.
_init_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _init_lock() -> asyncio.Lock:
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    lock: asyncio.Lock | None = _init_locks.get(loop)
    if lock is None:
        lock = _init_locks[loop] = asyncio.Lock()
    return lock


async def ensure_db() -> None:
    """`init_db` als dat in dit proces nog niet gebeurde. Gelijktijdige eerste verzoeken wachten op elkaar, zodat de
    migratie een keer loopt."""
    if _INITIALIZED:
        return
    async with _init_lock():
        if not _INITIALIZED:
            await init_db()


async def _count(table: str, user_id: str | None, extra: str = "") -> int:
    """Aantal rijen in `table`, voor één gebruiker of (zonder user_id) voor iedereen."""
    await ensure_db()
    where = [clause for clause in (extra, "user_id = ?" if user_id else "") if clause]
    sql = f"SELECT COUNT(*) AS count FROM {table}" + (" WHERE " + " AND ".join(where) if where else "")
    async with read() as conn:
        row = await fetchone(conn, sql, (user_id,) if user_id else ())
    return int(row["count"] if row else 0)


async def passkey_count(user_id: str | None = None) -> int:
    return await _count("passkey_credentials", user_id)


async def password_configured(user_id: str | None = None) -> bool:
    return await _count("password_credentials", user_id) > 0


async def oidc_linked(user_id: str) -> bool:
    return await _count("oidc_identities", user_id) > 0


async def mfa_enabled(user_id: str | None = None) -> bool:
    return await _count("mfa_totp", user_id, "confirmed = 1") > 0


async def recovery_codes_left(user_id: str | None = None) -> int:
    return await _count("mfa_recovery_codes", user_id)


async def passkey_registered(credential_id: str) -> bool:
    """Of dit passkey-id al geregistreerd is, voor welke gebruiker ook. Een id hoort bij precies een registratie."""
    await ensure_db()
    async with connect() as conn:
        return await fetchone(conn, "SELECT 1 FROM passkey_credentials WHERE id=?", (credential_id,)) is not None


async def credentials_exist() -> bool:
    """Ook een uitgezette OIDC-provider mag een bestaande installatie niet terug naar eerste installatie brengen."""
    return await passkey_count() > 0 or await password_configured() or await _count("oidc_identities", None) > 0


# Instellingen zonder geheim (keuzes, vlaggen): onversleuteld in app_settings.
async def get_setting(key: str, default: str = "") -> str:
    await ensure_db()
    async with read() as conn:
        row = await fetchone(conn, "SELECT value FROM app_settings WHERE key=?", (key,))
    return str(row["value"]) if row else default


_UPSERT_SETTING_SQL: str = """
    INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
"""


async def set_setting(key: str, value: str) -> None:
    await ensure_db()
    async with connect() as conn:
        await conn.execute(_UPSERT_SETTING_SQL, (key, value, utcnow().isoformat()))
        await conn.commit()


SETTING_AUTH_MODE = "AUTH_MODE"  # "none" = bewust zonder inloggen; verder afgeleid uit de aanwezige gegevens
SETTING_SESSION_EPOCH = "SESSION_EPOCH"


async def auth_mode() -> str:
    return await get_setting(SETTING_AUTH_MODE)


async def auth_required() -> bool:
    """Moet je inloggen? Niet als de beheerder inloggen uitzette of er bewust voor koos het over te slaan."""
    if not auth_enabled():
        return False
    if await credentials_exist():
        return True
    return await auth_mode() != "none"


async def session_epoch(user_id: str = OWNER_ID) -> int:
    await ensure_db()
    async with read() as conn:
        row = await fetchone(conn, "SELECT session_epoch FROM users WHERE id = ?", (user_id,))
    return int(row["session_epoch"]) if row else 0


async def bump_session_epoch(user_id: str = OWNER_ID) -> int:
    """Maak alle bestaande sessies van een gebruiker ongeldig (bij een nieuw wachtwoord of uitgezette MFA)."""
    await ensure_db()
    async with connect() as conn:
        await conn.execute("UPDATE users SET session_epoch = session_epoch + 1 WHERE id = ?", (user_id,))
        await conn.commit()
    return await session_epoch(user_id)


async def credential_rows(user_id: str = OWNER_ID) -> list[dict[str, Any]]:
    await ensure_db()
    async with connect() as conn:
        rows = await conn.execute_fetchall(
            """
            SELECT
              c.id,
              c.credential_name,
              c.created_at,
              c.last_used_at,
              c.sign_count,
              u.username
            FROM passkey_credentials c
            JOIN users u ON u.id = c.user_id
            WHERE c.user_id = ?
            ORDER BY c.created_at DESC
            """,
            (user_id,),
        )
    return [dict(row) for row in rows]


async def secret_box() -> Fernet:
    """Versleuteling voor opgeslagen koppelingen (Mealie-token, AH-token) en het MFA-geheim."""
    return Fernet(base64.urlsafe_b64encode(await _derive("stored-secrets")))


async def set_secret(key: str, value: str) -> None:
    await ensure_db()
    encrypted = (await secret_box()).encrypt(value.encode("utf-8")).decode("ascii")
    async with connect() as conn:
        await conn.execute(_UPSERT_SETTING_SQL, (key, encrypted, utcnow().isoformat()))
        await conn.commit()


# Inloggegevens en cookies van verwijderde functies (AH website-koppeling, Jumbo).
OBSOLETE_SECRET_KEYS = (
    "AH_USERNAME",
    "AH_PASSWORD",
    "AH_COOKIES",
    "JUMBO_USERNAME",
    "JUMBO_PASSWORD",
    "JUMBO_COOKIES",
)


async def purge_obsolete_secrets() -> int:
    """Verwijder opgeslagen gegevens van functies die niet meer bestaan; geeft het aantal rijen."""
    await init_db()  # idempotent (CREATE TABLE IF NOT EXISTS), werkt ook voor een nieuwe data-map
    placeholders = ",".join("?" for _ in OBSOLETE_SECRET_KEYS)
    async with connect() as conn:
        cursor = await conn.execute(f"DELETE FROM app_settings WHERE key IN ({placeholders})", OBSOLETE_SECRET_KEYS)
        await conn.commit()
        return cursor.rowcount


async def delete_secret(key: str) -> None:
    await ensure_db()
    async with connect() as conn:
        await conn.execute("DELETE FROM app_settings WHERE key=?", (key,))
        await conn.commit()


async def get_secret(key: str) -> str:
    await ensure_db()
    async with read() as conn:
        row = await fetchone(conn, "SELECT value FROM app_settings WHERE key=?", (key,))
    if not row:
        return ""
    value = str(row["value"] or "")
    try:
        return (await secret_box()).decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        # Een versleutelde waarde met een andere sleutel is onleesbaar (opnieuw koppelen), geen tekst om terug te geven.
        return "" if value.startswith("gAAAA") else value


async def create_token(user_id: str, username: str, *, epoch: int | None = None, sid: str | None = None, auth_time: int | None = None) -> str:
    """Een sessietoken. `sid` (de sessie, blijft gelijk bij een verlenging, uitloggen trekt hem in) en `auth_time` (de inlog)
    komen bij een verlenging uit de gecontroleerde cookie, net als `epoch`: zo draagt een verlenging nooit een nieuwere
    sessieteller dan de cookie die hem verdiende."""
    now: datetime = utcnow()
    return jwt.encode(
        {
            "sub": user_id,
            "usr": username,
            "ep": await session_epoch(user_id) if epoch is None else epoch,
            "sid": sid or secrets.token_hex(16),
            "auth_time": int(now.timestamp()) if auth_time is None else auth_time,
            "iat": now,
            "exp": now + timedelta(seconds=session_max_age_seconds()),
        },
        await signing_secret(),
        algorithm="HS256",
    )


async def _session_revoked(conn: aiosqlite.Connection | readers.Reader, sid: Any) -> bool:
    if not sid:
        return False  # een token van voor 4.10.3 heeft geen sessie-id en verloopt binnen een dag
    return await fetchone(conn, "SELECT 1 FROM revoked_sessions WHERE sid=?", (str(sid),)) is not None


async def revoke_session(token: str) -> str:
    """Uitloggen: de sessie van `token` (en elke verlenging ervan, dezelfde `sid`) is vanaf nu ongeldig, ook al is het token nog
    niet verlopen. De rij blijft staan tot de laatste verlenging verlopen kan zijn, oude rijen gaan er meteen uit. Geeft het
    sessie-id, of "" als het token er geen heeft."""
    try:
        payload: dict[str, Any] = jwt.decode(token, await signing_secret(), algorithms=["HS256"], options={"verify_exp": False})
    except Exception:
        return ""
    sid: Any = payload.get("sid")
    if not sid:
        return ""
    auth_time: float = float(payload.get("auth_time") or payload.get("iat") or utcnow().timestamp())
    expires_at: datetime = datetime.fromtimestamp(auth_time, tz=timezone.utc) + timedelta(
        seconds=SESSION_ABSOLUTE_SECONDS + session_max_age_seconds()
    )
    async with connect() as conn:
        await conn.execute("DELETE FROM revoked_sessions WHERE expires_at < ?", (utcnow().isoformat(),))
        await conn.execute("INSERT OR REPLACE INTO revoked_sessions (sid, expires_at) VALUES (?, ?)", (str(sid), expires_at.isoformat()))
        await conn.commit()
    return str(sid)


async def verify_token(token: str) -> dict[str, Any] | None:
    try:
        return jwt.decode(token, await signing_secret(), algorithms=["HS256"])
    except Exception:
        return None


def _request_token() -> tuple[str, bool]:
    """Het sessietoken van deze aanvraag (de cookie, anders `Authorization: Bearer`) en of het uit de cookie kwam."""
    token = str(request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
    if token:
        return token, True
    auth_header = request.headers.get("Authorization", "")
    return (auth_header[7:].strip(), False) if auth_header.startswith("Bearer ") else ("", False)


async def current_session() -> tuple[str, int]:
    """Het sessie-id (`sid`) en de sessieteller van het token van deze aanvraag, of ("", 0) zonder. Of de sessie nog geldt,
    zegt `current_user`: roep die eerst aan. Voor push.py, dat een push-abonnement aan de sessie koppelt."""
    token, _ = _request_token()
    payload = await verify_token(token) if token else None
    if not payload or payload.get("purpose"):
        return "", 0
    return str(payload.get("sid") or ""), int(payload.get("ep") or 0)


async def recently_signed_in() -> bool:
    """Of de sessie van deze aanvraag hooguit `RECENT_SIGN_IN_SECONDS` geleden met een inlog begon. Een verlenging telt niet."""
    payload = await _session_payload()
    signed_in: Any = payload.get("auth_time") or payload.get("iat") if payload else None
    return signed_in is not None and utcnow().timestamp() - float(signed_in) <= RECENT_SIGN_IN_SECONDS


async def _session_payload() -> dict[str, Any] | None:
    token, _ = _request_token()
    payload = await verify_token(token) if token else None
    return None if not payload or payload.get("purpose") else payload


async def sign_out_elsewhere(user: dict[str, Any]) -> str:
    """Maakt alle sessies (en AI-tokens) van `user` ongeldig en geeft een nieuw token voor de sessie van deze aanvraag: dezelfde
    `sid` en dezelfde inlogtijd, met de nieuwe sessieteller."""
    payload = await _session_payload() or {}
    epoch: int = await bump_session_epoch(user["id"])
    return await create_token(
        user["id"], user["username"], epoch=epoch, sid=payload.get("sid"), auth_time=payload.get("auth_time") or payload.get("iat")
    )


def _device_cookie(user_id: str) -> str:
    return DEVICE_COOKIE_PREFIX + hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:12]


async def _device_of(name: str) -> tuple[str, str]:
    """(gebruiker, apparaat-id) uit een ondertekende apparaatcookie van deze aanvraag, of ("", "")."""
    payload = await verify_token(request.cookies.get(name) or "")
    if not payload or payload.get("purpose") != "device":
        return "", ""
    return str(payload.get("sub") or ""), str(payload.get("did") or "")


async def device_id(user_id: str) -> str:
    """Het id van deze browser als `user_id` er eerder inlogde, anders ""."""
    owner, did = await _device_of(_device_cookie(user_id))
    return did if owner == user_id else ""


async def known_device() -> bool:
    """Of er op deze browser eerder iemand inlogde."""
    for name in request.cookies:
        if name.startswith(DEVICE_COOKIE_PREFIX) and (await _device_of(name))[1]:
            return True
    return False


async def remember_device(response: Any, user_id: str) -> None:
    """Zet (of verlengt) de apparaatcookie van `user_id` op het antwoord van een geslaagde inlog."""
    now: datetime = utcnow()
    token: str = jwt.encode(
        {
            "purpose": "device",
            "sub": user_id,
            "did": await device_id(user_id) or secrets.token_hex(16),
            "exp": now + timedelta(seconds=DEVICE_SECONDS),
        },
        await signing_secret(),
        algorithm="HS256",
    )
    response.set_cookie(
        _device_cookie(user_id),
        token,
        max_age=DEVICE_SECONDS,
        httponly=True,
        secure=request_is_secure(),
        samesite="Lax",
        path=DEVICE_COOKIE_PATH,
    )


async def current_user() -> dict[str, Any] | None:
    await ensure_db()
    token, from_cookie = _request_token()
    payload = await verify_token(token) if token else None
    if not payload:
        return None
    if payload.get("purpose"):
        return None  # een kaartje voor een tussenstap (bijvoorbeeld MFA) is geen sessie
    async with read() as conn:
        row = await fetchone(conn, "SELECT id, username, created_at, session_epoch FROM users WHERE id=?", (payload.get("sub"),))
        if not row or int(payload.get("ep") or 0) != int(row["session_epoch"]) or await _session_revoked(conn, payload.get("sid")):
            return None
    now: float = utcnow().timestamp()
    auth_time: int = int(payload.get("auth_time") or payload.get("iat") or now)
    if from_cookie and now - float(payload.get("iat") or 0) >= SESSION_RENEW_AFTER_SECONDS and now - auth_time < SESSION_ABSOLUTE_SECONDS:
        # De after_request-hook zet de verse cookie, met de sessieteller, sessie-id en inlogtijd van deze gecontroleerde cookie.
        g.renew_session = {
            "user_id": str(row["id"]),
            "username": str(row["username"]),
            "epoch": int(row["session_epoch"]),
            "sid": payload.get("sid"),
            "auth_time": auth_time,
        }
    user = {"id": row["id"], "username": row["username"], "created_at": row["created_at"]}
    return {**user, "role": "owner" if user["id"] == OWNER_ID else "user"}


async def acting_user_id() -> str:
    """Wie de aanvraag doet: de ingelogde gebruiker, of de eigenaar zolang er nog niemand is ingelogd (eerste start)."""
    user = await current_user()
    return user["id"] if user else OWNER_ID


async def is_owner() -> bool:
    """De eigenaar (beheerder) mag koppelen en gebruikers beheren. Zonder inlog is iedereen de beheerder."""
    if not await auth_required():
        return True
    user = await current_user()
    return bool(user and user["id"] == OWNER_ID)


# De uitdaging (challenge) van een passkey hoort bij een poging, niet bij een gedeelde plek: de server ondertekent hem zelf, met
# het doel en de vervaltijd erin, en bewaart hem niet. Zo kan niemand de uitdaging van een ander overschrijven of verdringen, en
# kost een aanvraag zonder inlog geen rij. Alleen een geslaagde poging laat een rij achter (`use_challenge`), tot de uitdaging
# verlopen is: daarmee werkt hij een keer.
_NONCE_BYTES = 16
_CHALLENGE_BYTES = _NONCE_BYTES + 8 + 32


async def _challenge_mac(purpose: str, body: bytes) -> bytes:
    return hmac.digest(await _derive("challenges"), purpose.encode("utf-8") + b"\0" + body, "sha256")


async def issue_challenge(purpose: str) -> bytes:
    """Een nieuwe uitdaging voor `purpose` ("login", "register:<gebruiker>"), `CHALLENGE_SECONDS` geldig."""
    body: bytes = secrets.token_bytes(_NONCE_BYTES) + (int(utcnow().timestamp()) + CHALLENGE_SECONDS).to_bytes(8, "big")
    return body + await _challenge_mac(purpose, body)


async def answered_challenge(purpose: str, credential: Any) -> bytes | None:
    """De uitdaging die `credential` beantwoordt (uit `clientDataJSON`), als deze server hem voor `purpose` uitgaf en hij niet
    verlopen of gebruikt is. Anders None."""
    try:
        challenge: bytes = b64url_decode(json.loads(b64url_decode(credential["response"]["clientDataJSON"]))["challenge"])
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return None
    body: bytes = challenge[:-32]
    if len(challenge) != _CHALLENGE_BYTES or not hmac.compare_digest(challenge[-32:], await _challenge_mac(purpose, body)):
        return None
    if int.from_bytes(body[_NONCE_BYTES:], "big") < utcnow().timestamp():
        return None
    async with connect() as conn:
        used = await fetchone(conn, "SELECT 1 FROM auth_challenges WHERE key = ?", (_used_key(challenge),))
    return None if used else challenge


def _used_key(challenge: bytes) -> str:
    return f"gebruikt:{challenge[:_NONCE_BYTES].hex()}"


async def use_challenge(challenge: bytes) -> bool:
    """Verbruikt een uitdaging na een geslaagde controle. False als een ander verzoek hem net eerder verbruikte."""
    now: datetime = utcnow()
    async with connect() as conn:
        await conn.execute("DELETE FROM auth_challenges WHERE expires_at < ?", (now.isoformat(),))
        cursor = await conn.execute(
            "INSERT OR IGNORE INTO auth_challenges (key, challenge, expires_at) VALUES (?, ?, ?)",
            (_used_key(challenge), b"", (now + timedelta(seconds=CHALLENGE_SECONDS)).isoformat()),
        )
        await conn.commit()
        return cursor.rowcount == 1


async def store_challenge(key: str, challenge: bytes) -> None:
    await ensure_db()
    expires_at = (utcnow() + timedelta(minutes=5)).isoformat()
    async with connect() as conn:
        await conn.execute("DELETE FROM auth_challenges WHERE expires_at < ?", (utcnow().isoformat(),))
        await conn.execute(
            """
            INSERT INTO auth_challenges (key, challenge, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET challenge=excluded.challenge, expires_at=excluded.expires_at
            """,
            (key, challenge, expires_at),
        )
        await conn.commit()


async def pop_challenge(key: str) -> bytes | None:
    """De challenge onder `key`, een keer. Lezen en wissen zijn een opdracht (`DELETE ... RETURNING`), dus twee verzoeken
    tegelijk krijgen nooit allebei dezelfde challenge. Een verlopen challenge geeft None en verdwijnt ook."""
    await ensure_db()
    now = utcnow().isoformat()
    async with connect() as conn:
        row = await fetchone(conn, "DELETE FROM auth_challenges WHERE key=? RETURNING challenge, expires_at", (key,))
        await conn.execute("DELETE FROM auth_challenges WHERE expires_at < ?", (now,))
        await conn.commit()
    return bytes(row["challenge"]) if row and str(row["expires_at"]) >= now else None


def _verify_registration(credential: dict[str, Any], challenge: bytes, rp: str, origins: list[str]) -> tuple[bytes, bytes, int]:
    result = verify_registration_response(
        credential=credential,
        expected_challenge=challenge,
        expected_rp_id=rp,
        expected_origin=origins,
        require_user_verification=False,
        supported_pub_key_algs=[COSEAlgorithmIdentifier.ECDSA_SHA_256],
    )
    return result.credential_id, result.credential_public_key, result.sign_count


async def check_registration(credential: dict[str, Any], challenge: bytes) -> tuple[bytes, bytes, int]:
    """Controleert een nieuwe passkey met py_webauthn. Geeft (credential-id, COSE-sleutel, teller) of gooit een fout.

    Alleen ES256 (dat is wat de opties aanbieden). Aanwezigheid is verplicht, verificatie niet: een wachtwoordmanager
    als Enpass ontgrendelt met zijn eigen hoofdwachtwoord en meldt de verificatievlag niet, en een beveiligingssleutel
    zonder pincode kan het niet. De controle loopt in een thread, net als bij `check_assertion`.
    """
    return await asyncio.to_thread(_verify_registration, credential, challenge, rp_id(), rp_origins())


def _verify_assertion(credential: dict[str, Any], challenge: bytes, public_key: bytes, rp: str, origins: list[str]) -> int:
    result = verify_authentication_response(
        credential=credential,
        expected_challenge=challenge,
        expected_rp_id=rp,
        expected_origin=origins,
        credential_public_key=public_key,
        credential_current_sign_count=0,
        require_user_verification=False,
    )
    return result.new_sign_count


async def check_assertion(credential: dict[str, Any], challenge: bytes, public_key: bytes) -> int:
    """Controleert de ondertekening van een passkey-aanmelding met py_webauthn. Geeft de nieuwe teller of gooit een fout.

    Het nakijken van de handtekening loopt in een thread, buiten de event loop. De verwachte host en origins komen uit
    het verzoek, die lezen we vooraf. De tellercontrole staat uit (huidige teller 0): synced passkeys melden 0 en deze
    app bewaarde de teller nooit om op te weigeren. Een teller die terugloopt komt wel in het auditlog (`_note_sign_count`).
    """
    return await asyncio.to_thread(_verify_assertion, credential, challenge, public_key, rp_id(), rp_origins())


async def _note_sign_count(stored: aiosqlite.Row, count: int) -> int:
    """De teller om te bewaren. Loopt hij terug terwijl beide kanten tellen, dan werkt er misschien een kopie van de passkey: dat
    komt in het auditlog. Weigeren doet de app niet, want niet elke wachtwoordmanager telt betrouwbaar door."""
    before: int = int(stored["sign_count"] or 0)
    if not before or not count or count > before:
        return count
    from . import audit  # lokaal: audit importeert dit module

    log.warning("De teller van een passkey liep terug (%d na %d)", count, before)
    await audit.record(
        kind="auth",
        service="auth",
        action="passkey sign counter went back",
        ok=False,
        actor=f"app:{stored['username']}",
        error="De teller van deze passkey liep terug / The counter of this passkey went back",
        detail={"passkey": str(stored["credential_name"]), "before": before, "after": count, "ip": request.remote_addr or ""},
    )
    return before


def forget_runtime_state() -> None:
    """Vergeet wat er in het geheugen staat over de database en het geheim (na het wissen van de data-map)."""
    global _INITIALIZED
    _INITIALIZED = False
    _SCHEMAS_READY.clear()
    _DIRS_MADE.clear()  # de map kan weg zijn: de volgende verbinding maakt hem weer aan
    _master_secrets.clear()
    forget_cached_data()


def remember_cache(clear: Callable[[], None]) -> Callable[[], None]:
    """Laat `clear` lopen bij `forget_cached_data`. Geeft de functie die hem weer loslaat (een app die stopt)."""
    _DATA_CACHES.append(clear)

    def release() -> None:
        if clear in _DATA_CACHES:
            _DATA_CACHES.remove(clear)

    return release


def forget_cached_data() -> None:
    """Wist wat de modules uit de gegevens van de database afleidden (`remember_cache`): de gegevens zijn veranderd, het schema niet.
    Ook de open leesverbindingen gaan dicht (`readers.retire_all`): na een fabrieksreset hebben ze het oude bestand nog open, en
    na het terugzetten van een back-up begint de volgende lezing op een nieuwe verbinding."""
    readers.retire_all()
    for clear in _DATA_CACHES[:]:
        clear()


def set_session_cookie(response: Any, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=session_max_age_seconds(),
        httponly=True,
        secure=https_policy.required() or request_is_secure(),
        samesite="Lax",
        path="/",
    )


async def cookie_response(payload: dict[str, Any], token: str | None = None, status: int = 200):
    result = await make_response(jsonify(payload), status)
    if token:
        set_session_cookie(result, token)
        payload_of_token = await verify_token(token)
        if payload_of_token:
            await remember_device(result, str(payload_of_token["sub"]))
    return result


async def renew_session_cookie(response: Any) -> Any:
    """De after_request-hook: een sessie die `current_user` ouder dan een dag vond krijgt een verse cookie, behalve als het
    antwoord de cookie zelf al zet of wist (inloggen, uitloggen)."""
    renew: dict[str, Any] | None = g.get("renew_session")
    if not renew or any(header.startswith(f"{SESSION_COOKIE_NAME}=") for header in response.headers.getlist("Set-Cookie")):
        return response
    set_session_cookie(
        response, await create_token(renew["user_id"], renew["username"], epoch=renew["epoch"], sid=renew["sid"], auth_time=renew["auth_time"])
    )
    await remember_device(response, renew["user_id"])
    return response


async def clear_cookie_response(payload: dict[str, Any]):
    result = await make_response(jsonify(payload))
    result.delete_cookie(SESSION_COOKIE_NAME, path="/", secure=https_policy.required() or request_is_secure(), samesite="Lax")
    return result


def _passkey_refused(exc: Exception) -> tuple[Any, int]:
    """Een passkey die de controle niet haalt. De reden staat in het log, niet in het antwoord."""
    log.warning("Een passkey is niet geaccepteerd: %s: %r", type(exc).__name__, str(exc)[:500])
    text = tr(
        "De passkey is niet geaccepteerd. Probeer het opnieuw; de reden staat in het log van de server.",
        "The passkey was not accepted. Try again; the reason is in the server log.",
    )
    return jsonify({"error": text}), 400


def register_routes(app: Quart) -> None:
    app.after_request(renew_session_cookie)

    @app.get("/.well-known/webauthn")
    async def webauthn_well_known():
        return jsonify({"origins": rp_origins()})

    @app.get("/api/auth/status")
    async def auth_status():
        from . import oidc

        user = await current_user()
        configured = await credentials_exist()
        required = await auth_required()
        oidc_status = await oidc.public_status()
        payload = {
            "enabled": required,
            "envEnabled": auth_enabled(),
            "configured": configured,
            "credentialCount": await passkey_count(),
            "methods": {"passkey": await passkey_count() > 0, "password": await password_configured(), "oidc": oidc_status["enabled"]},
            "oidc": oidc_status,
            "oidcFeedback": oidc.error_message(request.args["oidcError"]) if request.args.get("oidcError") in oidc.ERRORS else "",
            "setupRequired": required and not configured,
            "authenticated": bool(user),
            "username": user["username"] if user else None,
            "userId": user["id"] if user else None,
            "role": user["role"] if user else ("owner" if not required else None),
            "isOwner": await is_owner(),
            "rpId": rp_id(),
            "rpOrigins": rp_origins(),
        }
        if user or not required:
            uid = user["id"] if user else OWNER_ID
            payload["credentialCount"] = await passkey_count(uid)
            payload["passwordConfigured"] = await password_configured(uid)
            payload["mfaEnabled"] = await mfa_enabled(uid)
            payload["recoveryCodesLeft"] = await recovery_codes_left(uid)
            payload["oidcIdentities"] = await oidc.identities(uid)
            from . import profile  # late import: profile gebruikt dit module

            payload.update(await profile.get(uid))
        return jsonify(payload)

    @app.get("/api/auth/credentials")
    async def credentials_list():
        if await auth_required() and await credentials_exist() and not await current_user():
            return jsonify({"error": tr("Je bent niet ingelogd. Log opnieuw in.", "You are not signed in. Sign in again.")}), 401
        return jsonify({"credentials": await credential_rows(await acting_user_id())})

    @app.delete("/api/auth/credentials/<credential_id>")
    async def credentials_delete(credential_id: str):
        if await auth_required() and not await current_user():
            return jsonify({"error": tr("Je bent niet ingelogd. Log opnieuw in.", "You are not signed in. Sign in again.")}), 401
        uid = await acting_user_id()  # alleen je eigen passkeys
        last_allowed = not await auth_required() or await password_configured(uid)  # buiten de verbinding hieronder
        async with connect() as conn:
            row = await fetchone(conn, "SELECT id FROM passkey_credentials WHERE id=? AND user_id=?", (credential_id, uid))
            if not row:
                return jsonify({"error": tr("Niet gevonden.", "Not found.")}), 404
            count = await fetchone(conn, "SELECT COUNT(*) AS count FROM passkey_credentials WHERE user_id=?", (uid,))
            if int(count["count"] if count else 0) <= 1 and not last_allowed:
                return jsonify({"error": tr("Je kunt de laatste passkey niet verwijderen.", "You cannot delete the last passkey.")}), 400
            await conn.execute("DELETE FROM passkey_credentials WHERE id=?", (credential_id,))
            await conn.commit()
        # Wie met deze passkey binnen is, logt overal uit, net als bij een nieuw wachtwoord; alleen deze sessie blijft.
        user = await current_user()
        token = await sign_out_elsewhere(user) if user else None
        if not user:
            await bump_session_epoch(uid)
        return await cookie_response({"status": "deleted", "remaining": await passkey_count(uid)}, token)

    @app.post("/api/auth/confirm/options")
    async def confirm_options():
        """De uitdaging voor de passkey waarmee een ingelogde gebruiker bevestigt wie hij is (`auth_password.confirm_identity`)."""
        user = await current_user()
        if not user or not await passkey_count(user["id"]):
            return jsonify({"error": tr("Bevestigen met een passkey kan hier niet.", "Confirming with a passkey is not possible here.")}), 400
        return jsonify(
            {
                "status": "ok",
                "options": {
                    "challenge": b64url_encode(await issue_challenge(f"confirm:{user['id']}")),
                    "timeout": 60000,
                    "rpId": rp_id(),
                    "allowCredentials": [{"type": "public-key", "id": row["id"]} for row in await credential_rows(user["id"])],
                    "userVerification": "preferred",
                },
            }
        )

    @app.post("/api/auth/register/options")
    async def register_options():
        if not auth_enabled():
            return jsonify({"error": tr("Inloggen met een passkey staat uit.", "Passkey sign-in is disabled.")}), 400
        body = await request_body.json_object()
        from . import auth_password, first_run, users  # lokaal: die importeren dit module

        invite = None
        if body.get("invite"):
            invite = await users.find_invite(body.get("invite"))
            if not invite:
                return jsonify(
                    {"error": tr("Deze uitnodiging bestaat niet meer of is verlopen.", "This invitation no longer exists or has expired.")}
                ), 404
        elif await credentials_exist() and await auth_required() and not await current_user():
            return jsonify({"error": tr("Log eerst in om nog een passkey toe te voegen.", "Sign in first to add another passkey.")}), 401
        elif refused := await first_run.refuse(body) or await auth_password.confirm_identity(body.get("confirm")):
            return refused

        credential_name = str(body.get("credentialName") or body.get("credential_name") or "Owner passkey").strip()
        if invite:
            user_id = invite["userId"]
            username = invite["username"] if invite["kind"] == "reset" else str(body.get("username") or invite["username"]).strip()
            problem = None if invite["kind"] == "reset" else await users.check_new_username(username, invite)
            if problem:
                return jsonify({"error": problem}), 400
        else:
            user_id = await acting_user_id()
            current = await current_user()
            # Alleen de eigenaar kan zijn naam wijzigen; een gewone gebruiker houdt zijn eigen naam.
            username = (str(body.get("username") or "admin").strip() or "admin") if user_id == OWNER_ID or not current else current["username"]
        challenge = await issue_challenge(f"register:{user_id}")
        async with connect() as conn:
            rows = await conn.execute_fetchall("SELECT id FROM passkey_credentials WHERE user_id=? ORDER BY created_at", (user_id,))

        options = {
            "rp": {"name": rp_name(), "id": rp_id()},
            "user": {"id": b64url_encode(user_id.encode("utf-8")), "name": username, "displayName": username},
            "challenge": b64url_encode(challenge),
            "pubKeyCredParams": [{"type": "public-key", "alg": -7}],
            "timeout": 60000,
            "authenticatorSelection": {"residentKey": "preferred", "userVerification": "preferred"},
            "excludeCredentials": [{"type": "public-key", "id": row["id"]} for row in rows],
            "attestation": "none",
        }
        return jsonify({"status": "ok", "userId": user_id, "username": username, "credentialName": credential_name, "options": options})

    @app.post("/api/auth/register/verify")
    async def register_verify():
        await ensure_db()
        if not auth_enabled():
            return jsonify({"error": tr("Inloggen met een passkey staat uit.", "Passkey sign-in is disabled.")}), 400
        body = await request_body.json_object()
        from . import first_run, users  # lokaal: die importeren dit module

        invite = None
        if body.get("invite"):
            invite = await users.find_invite(body.get("invite"))
            if not invite:
                return jsonify(
                    {"error": tr("Deze uitnodiging bestaat niet meer of is verlopen.", "This invitation no longer exists or has expired.")}
                ), 404
            user_id = invite["userId"]
            username = invite["username"] if invite["kind"] == "reset" else str(body.get("username") or invite["username"]).strip()
        else:
            if await credentials_exist() and await auth_required() and not await current_user():
                return jsonify({"error": tr("Log eerst in om nog een passkey toe te voegen.", "Sign in first to add another passkey.")}), 401
            if refused := await first_run.refuse(body):
                return refused
            user_id = await acting_user_id()  # een passkey kun je alleen voor jezelf toevoegen
            current = await current_user()
            username = (str(body.get("username") or "admin").strip() or "admin") if user_id == OWNER_ID or not current else current["username"]
        credential_name = str(body.get("credentialName") or body.get("credential_name") or "Owner passkey").strip()
        credential = body.get("credential") or {}
        challenge = await answered_challenge(f"register:{user_id}", credential)
        if not challenge:
            return jsonify({"error": tr("Deze inlogpoging is verlopen. Probeer het opnieuw.", "This sign-in attempt has expired. Try again.")}), 400

        try:
            credential_id, cose_key_bytes, sign_count = await check_registration(credential, challenge)
            credential_id_b64 = b64url_encode(credential_id)
        except Exception as exc:
            return _passkey_refused(exc)
        if not await use_challenge(challenge):
            return jsonify({"error": tr("Deze inlogpoging is verlopen. Probeer het opnieuw.", "This sign-in attempt has expired. Try again.")}), 400

        def already_registered():
            text = tr("Deze passkey is al geregistreerd. Gebruik een andere passkey.", "This passkey is already registered. Use a different passkey.")
            return jsonify({"error": text}), 409

        # Een passkey-id kan maar een keer worden geregistreerd. Deze controle staat voor alles wat iets verandert.
        if await passkey_registered(credential_id_b64):
            return already_registered()

        from . import onboarding  # lokaal: onboarding importeert dit module

        if invite:
            if invite["kind"] == "new" and (taken := await users.check_new_username(username, invite)):
                return jsonify({"error": taken}), 409
        elif user_id == OWNER_ID:
            await onboarding.begin()
        now = utcnow().isoformat()
        async with connect() as conn:  # het account en de passkey in een transactie: allebei of geen van beide
            if invite:
                try:
                    await users.prepare_account(conn, invite, username)  # nieuw account, of de oude inloggegevens wissen bij een reset
                except users.UsernameTaken:
                    await conn.rollback()
                    return jsonify(
                        {"error": tr("Deze naam is al in gebruik. Kies een andere.", "This name is already taken. Choose another one.")}
                    ), 409
            await conn.execute(
                """
                INSERT INTO users (id, username, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET username=excluded.username
                """,
                (user_id, username, now),
            )
            try:
                await conn.execute(
                    """
                    INSERT INTO passkey_credentials (id, user_id, public_key, sign_count, credential_name, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (credential_id_b64, user_id, cose_key_bytes, sign_count, credential_name, now),
                )
            except sqlite3.IntegrityError:  # een ander verzoek registreerde dit id net eerder
                await conn.rollback()
                return already_registered()
            await conn.commit()
        if invite:
            await users.consume_invite(invite["id"])
        elif user_id == OWNER_ID:
            await set_setting(SETTING_AUTH_MODE, "passkey")
            await first_run.finish()
        token = await create_token(user_id, username)
        return await cookie_response({"status": "ok", "username": username}, token)

    @app.post("/api/auth/login/options")
    async def login_options():
        await ensure_db()
        if not auth_enabled():
            return jsonify({"error": tr("Inloggen met een passkey staat uit.", "Passkey sign-in is disabled.")}), 400
        async with connect() as conn:
            rows = await conn.execute_fetchall("SELECT id FROM passkey_credentials ORDER BY created_at")
        if not rows:
            return jsonify({"error": tr("Er is nog geen passkey ingesteld.", "No passkey has been set up yet.")}), 400
        challenge = await issue_challenge("login")
        return jsonify(
            {
                "status": "ok",
                "options": {
                    "challenge": b64url_encode(challenge),
                    "timeout": 60000,
                    "rpId": rp_id(),
                    "allowCredentials": [{"type": "public-key", "id": row["id"]} for row in rows],
                    "userVerification": "preferred",
                },
            }
        )

    @app.post("/api/auth/login/verify")
    async def login_verify():
        if not auth_enabled():
            return jsonify({"error": tr("Inloggen met een passkey staat uit.", "Passkey sign-in is disabled.")}), 400
        body = await request_body.json_object()
        credential = body.get("credential")
        if not isinstance(credential, dict):
            credential = {}
        credential_id = str(credential.get("id") or "")
        challenge = await answered_challenge("login", credential)
        if not credential_id:
            return jsonify({"error": tr("De passkey ontbreekt in het verzoek.", "The passkey is missing from the request.")}), 400
        if not challenge:
            return jsonify({"error": tr("Deze inlogpoging is verlopen. Probeer het opnieuw.", "This sign-in attempt has expired. Try again.")}), 400

        async with connect() as conn:
            stored = await fetchone(
                conn,
                """
                SELECT c.*, u.username
                FROM passkey_credentials c
                JOIN users u ON u.id = c.user_id
                WHERE c.id=?
                """,
                (credential_id,),
            )
        if not stored:
            return jsonify({"error": tr("Deze passkey is hier niet bekend.", "This passkey is not known here.")}), 400

        try:
            new_sign_count = await check_assertion(credential, challenge, bytes(stored["public_key"]))
        except Exception as exc:
            return _passkey_refused(exc)
        if not await use_challenge(challenge):
            return jsonify({"error": tr("Deze inlogpoging is verlopen. Probeer het opnieuw.", "This sign-in attempt has expired. Try again.")}), 400
        new_sign_count = await _note_sign_count(stored, new_sign_count)

        async with connect() as conn:
            await conn.execute(
                "UPDATE passkey_credentials SET sign_count=?, last_used_at=? WHERE id=?",
                (new_sign_count, utcnow().isoformat(), credential_id),
            )
            await conn.commit()
        token = await create_token(str(stored["user_id"]), str(stored["username"]))
        return await cookie_response({"status": "ok", "username": stored["username"]}, token)

    @app.post("/api/auth/logout")
    async def logout():
        cookie = str(request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
        header = request.headers.get("Authorization", "")
        bearer = header[7:].strip() if header.startswith("Bearer ") else ""
        for token in filter(None, dict.fromkeys((cookie, bearer))):
            sid = await revoke_session(token)  # de cookie wissen is niet genoeg: het token zelf blijft anders geldig tot hij verloopt
            if sid:
                from . import push  # lokaal: push importeert dit module

                await push.forget_session(sid)  # de meldingen van de kooktimers op dit toestel stoppen ook (issue #311)
        return await clear_cookie_response({"status": "ok"})


# Alleen de beheerder: Mealie en Albert Heijn koppelen, gebruikers beheren en de serverinstellingen. Gewone gebruikers
# zien de status ervan wel (/api/mealie/status, /api/ah/auth/status), maar kunnen niets wijzigen.
ADMIN_PREFIXES = (
    "/api/users",
    "/api/server-settings",
    "/api/audit",
    "/api/update",
    "/api/system",
    "/api/backup",
    "/api/price-archive",
    "/api/mealie/auth",
    "/api/prices/import",
    "/api/ah/auth/",
    "/api/picnic/auth/",
    "/api/jumbo/auth/",
    "/api/crisp/auth/",
    "/api/loose-names",
)
ADMIN_PATHS = {
    "/api/mealie/bulk-import/group",
    "/api/mealie/nutrition/backfill",
    "/api/offers/sync-all",
    "/api/offers/ai",
    "/api/offers/ai/test",
    "/api/offers/ai/review",
    "/api/offers/ai/search",
    "/api/offers/ai/search/plan",
    "/api/offers/ai/search/status",
    "/api/ah/auth",
    "/api/ah/explore",
    "/api/picnic/auth",
    "/api/picnic/explore",
    "/api/jumbo/auth",
    "/api/jumbo/explore",
    "/api/crisp/auth",
    "/api/crisp/explore",
    "/api/shared-links/export",
    "/api/telemetry",
}
ADMIN_EXCEPTIONS = {"/api/ah/auth/status", "/api/picnic/auth/status", "/api/jumbo/auth/status", "/api/crisp/auth/status"}


def admin_only(path: str) -> bool:
    if path in ADMIN_EXCEPTIONS:
        return False
    return path in ADMIN_PATHS or any(
        path == prefix or path.startswith(prefix + "/") or (prefix.endswith("/") and path.startswith(prefix)) for prefix in ADMIN_PREFIXES
    )


# De adressen van de pagina's (zie static/router.js). Ze geven dezelfde pagina als "/", met het inlogscherm als je niet bent
# ingelogd, dus ze zijn net zo openbaar als "/". De gegevens zelf komen via /api en daar geldt de gewone controle.
PAGE_ROOTS = ("recipes", "offers", "import", "stores", "meal-kits", "cart", "profile", "settings", "about")


def is_page_path(path: str) -> bool:
    return any(path == f"/{root}" or path.startswith(f"/{root}/") for root in PAGE_ROOTS)


# Zonder inlog bereikbaar. De MCP-ingang en OAuth controleren zelf hun toegangstoken (of, voor /oauth/authorize, de
# sessie).
_PUBLIC_PREFIXES: tuple[str, ...] = ("/static/", "/api/auth/", "/api/invites/", "/oauth/", "/.well-known/oauth-")
_PUBLIC_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/healthz",
        "/.well-known/webauthn",
        "/favicon.ico",
        "/mcp",
        # De onboarding moet ook voor de eerste inlog bereikbaar zijn.
        "/api/onboarding/status",
        "/api/onboarding/start",
    }
)


def _is_public_path(path: str) -> bool:
    return path in _PUBLIC_PATHS or is_page_path(path) or any(path.startswith(prefix) for prefix in _PUBLIC_PREFIXES)


async def require_auth_for_request() -> tuple[dict[str, Any], int] | None:
    """De before_request-hook van app.py: None als het verzoek door mag, anders de fout en de status."""
    if not await auth_required():
        return None
    path = request.path
    if _is_public_path(path):
        return None
    user = await current_user()
    if user:
        if admin_only(path) and user["id"] != OWNER_ID:
            return {"error": tr("Dit kan alleen de beheerder.", "Only the administrator can do this.")}, 403
        return None
    if not await credentials_exist():
        return {"error": tr("Stel eerst de beveiliging in.", "Set up security first.")}, 401
    return {"error": tr("Je bent niet ingelogd. Log opnieuw in.", "You are not signed in. Sign in again.")}, 401
