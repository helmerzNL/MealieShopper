"""Optionele OIDC-login. Bestaande gebruikers koppelen zelf; de provider bepaalt nooit de lokale rol."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import secrets
import sqlite3
from dataclasses import asdict, dataclass
from datetime import timedelta
from os import environ
from typing import Any
from urllib.parse import urlsplit

import httpx
from authlib.integrations.base_client.errors import OAuthError
from authlib.oauth2.rfc6749.errors import OAuth2Error
from authlib.oidc.core import CodeIDToken
from cryptography.fernet import InvalidToken
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from quart import Quart, Response, g, jsonify, redirect, request

from . import auth, auth_password, compute, forwarded, http_client, request_body, server_settings, throttle
from .i18n import tr

log = logging.getLogger(__name__)
SETTING_CONFIG = "OIDC_CONFIG"
SETTING_SECRET = "OIDC_CLIENT_SECRET"
CALLBACK_PATH = "/api/auth/oidc/callback"
FLOW_SECONDS = 300
MAX_FLOWS = 200
STARTS_PER_ADDRESS = 30  # begonnen inlogpogingen per adres binnen `FLOW_SECONDS`
MAX_DOCUMENT_BYTES = 256 * 1024
ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512")
DEFAULT_SCOPES = ("openid", "profile", "email")
OFF = {"0", "false", "no", "off"}


class OidcError(ValueError):
    """Een veilige foutcode, zonder providerantwoord, token of geheim."""


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    issuerUrl: str = ""
    clientId: str = ""
    clientSecret: str = ""
    providerName: str = "OIDC"
    groupClaim: str = "groups"
    requiredGroup: str = ""

    def fingerprint(self) -> str:
        return digest(json.dumps(asdict(self), sort_keys=True))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def https_url(value: str) -> str:
    try:
        httpx.URL(value)
        parts = urlsplit(value)
        parts.port
        loopback = parts.hostname == "localhost"
        if parts.hostname and not loopback:
            try:
                loopback = ipaddress.ip_address(parts.hostname).is_loopback
            except ValueError:
                pass
        valid = parts.scheme == "https" or (parts.scheme == "http" and loopback)
        if not valid or not parts.hostname or parts.username is not None or parts.password is not None or "?" in value or "#" in value:
            raise ValueError
        if any(ord(char) <= 32 or char == "\\" for char in value):
            raise ValueError
    except (ValueError, httpx.InvalidURL):
        raise OidcError("invalid_url") from None
    return value


def checked_config(values: dict[str, Any]) -> Config:
    if set(values) - set(Config.__dataclass_fields__) or not isinstance(values.get("enabled", False), bool):
        raise OidcError("invalid_config")
    defaults = asdict(Config())
    for key, value in values.items():
        if key == "enabled":
            defaults[key] = value
        elif not isinstance(value, str) or len(value) > (4096 if key == "clientSecret" else 512):
            raise OidcError("invalid_config")
        else:
            defaults[key] = value if key == "clientSecret" else value.strip()
    config = Config(**defaults)
    if config.issuerUrl:
        https_url(config.issuerUrl)
    if not config.providerName or len(config.providerName) > 120 or not config.groupClaim:
        raise OidcError("invalid_config")
    if config.enabled and not (config.issuerUrl and config.clientId and config.clientSecret):
        raise OidcError("incomplete_config")
    return config


async def config(*, environment_only: bool = False) -> Config:
    saved = "" if environment_only else await auth.get_setting(SETTING_CONFIG)
    if saved:
        try:
            values = json.loads(saved)
        except ValueError:
            raise OidcError("invalid_config") from None
        if not isinstance(values, dict):
            raise OidcError("invalid_config")
        values["clientSecret"] = await auth.get_secret(SETTING_SECRET)
        return checked_config(values)
    issuer = environ.get("OIDC_ISSUER_URL", "").strip()
    client_id = environ.get("OIDC_CLIENT_ID", "").strip()
    secret = environ.get("OIDC_CLIENT_SECRET", "")
    return checked_config(
        {
            "enabled": environ.get("OIDC_ENABLED", "true" if issuer or client_id or secret else "false").strip().lower() not in OFF,
            "issuerUrl": issuer,
            "clientId": client_id,
            "clientSecret": secret,
            "providerName": environ.get("OIDC_PROVIDER_NAME", "OIDC"),
            "groupClaim": environ.get("OIDC_GROUP_CLAIM", "groups"),
            "requiredGroup": environ.get("OIDC_REQUIRED_GROUP", ""),
        }
    )


async def callback_url() -> str:
    base, source = await server_settings.configured_base_url()
    https_url(base)
    if source == "auto" and urlsplit(base).hostname not in ("localhost", "127.0.0.1", "::1"):
        raise OidcError("public_url_required")
    return base + CALLBACK_PATH


async def public_status() -> dict[str, Any]:
    try:
        current = await config()
        if current.enabled:
            await callback_url()
        return {"enabled": current.enabled and auth.auth_enabled(), "providerName": current.providerName, "error": ""}
    except OidcError as exc:
        return {"enabled": False, "providerName": "OIDC", "error": str(exc)}


async def identities(user_id: str) -> list[dict[str, Any]]:
    await auth.ensure_db()
    async with auth.read() as conn:
        rows = await conn.fetchall("SELECT issuer, created_at FROM oidc_identities WHERE user_id = ?", (user_id,))
    return [{"issuer": row["issuer"], "createdAt": row["created_at"]} for row in rows]


async def settings_payload() -> dict[str, Any]:
    current = await config()
    values = asdict(current)
    del values["clientSecret"]
    values["secretConfigured"] = bool(current.clientSecret)
    values["source"] = "setting" if await auth.get_setting(SETTING_CONFIG) else "env"
    try:
        values["callbackUrl"] = await callback_url()
        values["error"] = ""
    except OidcError as exc:
        values["callbackUrl"] = ""
        values["error"] = str(exc)
    return values


async def read_document(url: str) -> dict[str, Any]:
    https_url(url)
    async with http_client.client("oidc", timeout=15.0, follow_redirects=False).stream("GET", url) as response:
        if response.status_code != 200:
            raise OidcError("provider_unavailable")
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            if len(raw) + len(chunk) > MAX_DOCUMENT_BYTES:
                raise OidcError("invalid_provider")
            raw.extend(chunk)
    try:
        result = await compute.run(json.loads, bytes(raw))
    except ValueError:
        raise OidcError("invalid_provider") from None
    if not isinstance(result, dict):
        raise OidcError("invalid_provider")
    return result


async def discovery(current: Config) -> dict[str, Any]:
    metadata = await read_document(current.issuerUrl.rstrip("/") + "/.well-known/openid-configuration")
    issuer = metadata.get("issuer")
    if not isinstance(issuer, str) or issuer.rstrip("/") != current.issuerUrl.rstrip("/"):
        raise OidcError("invalid_issuer")
    for key in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(metadata.get(key), str):
            raise OidcError("invalid_provider")
        https_url(metadata[key])
    return metadata


def validated_claims(token: dict[str, Any], keys: dict[str, Any], metadata: dict[str, Any], current: Config, nonce_hash: str) -> dict[str, Any]:
    encoded = token.get("id_token")
    if not isinstance(encoded, str) or len(encoded) > 32768:
        raise OidcError("invalid_token")
    if not isinstance(keys.get("keys"), list) or not keys["keys"] or not all(isinstance(key, dict) for key in keys["keys"]):
        raise OidcError("invalid_provider")
    try:
        decoded = jwt.decode(encoded, KeySet.import_key_set(keys), algorithms=ALGORITHMS)
        claims = CodeIDToken(
            decoded.claims,
            decoded.header,
            options={
                "iss": {"essential": True, "values": [metadata["issuer"]]},
                "aud": {"essential": True, "values": [current.clientId]},
                "nonce": {"essential": True},
            },
            params={"client_id": current.clientId, "access_token": token.get("access_token")},
        )
        claims.validate(leeway=60)
    except (JoseError, ValueError, TypeError, KeyError):
        raise OidcError("invalid_token") from None
    subject, nonce = claims.get("sub"), claims.get("nonce")
    if not isinstance(subject, str) or not subject or len(subject) > 255:
        raise OidcError("invalid_token")
    if not isinstance(nonce, str) or not secrets.compare_digest(digest(nonce), nonce_hash):
        raise OidcError("invalid_nonce")
    if claims.get("at_hash") and not token.get("access_token"):
        raise OidcError("invalid_token")
    if current.requiredGroup:
        groups = claims.get(current.groupClaim)
        if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups) or current.requiredGroup not in groups:
            raise OidcError("group_required")
    return dict(claims)


def authorization_scope(current: Config, metadata: dict[str, Any]) -> str:
    """Scopes voor het autorisatieverzoek: standaard `openid profile email`, aangevuld met de groepsscope zodra `requiredGroup` aan staat."""
    scopes = list(DEFAULT_SCOPES)
    if current.requiredGroup:
        supported = metadata.get("scopes_supported")
        if isinstance(supported, list):
            for wanted in (current.groupClaim, "groups"):
                if wanted and not any(ch.isspace() for ch in wanted) and wanted in supported:
                    if wanted not in scopes:
                        scopes.append(wanted)
                    break
        elif current.groupClaim == "groups":
            scopes.append("groups")
    return " ".join(scopes)


async def begin(mode: str) -> tuple[str, str, str]:
    current = await config()
    if not current.enabled or not auth.auth_enabled():
        raise OidcError("disabled")
    user = await auth.current_user()
    if mode == "link" and not user:
        raise OidcError("login_required")
    uri = await callback_url()
    metadata = await discovery(current)
    state, nonce, verifier, binding = (secrets.token_urlsafe(32) for _ in range(4))
    sid, epoch = await auth.current_session() if mode == "link" else ("", 0)
    verifier_box = (await auth.secret_box()).encrypt(verifier.encode()).decode("ascii")
    async with auth.connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute("DELETE FROM oidc_flows WHERE expires_at < ?", (auth.utcnow().isoformat(),))
        count = await auth.fetchone(conn, "SELECT COUNT(*) AS n FROM oidc_flows")
        if count and count["n"] >= MAX_FLOWS:
            # Vol: de oudste poging maakt plaats, een koppeling van een ingelogde gebruiker als laatste.
            await conn.execute(
                "DELETE FROM oidc_flows WHERE state_hash IN (SELECT state_hash FROM oidc_flows ORDER BY mode = 'link', expires_at LIMIT ?)",
                (count["n"] - MAX_FLOWS + 1,),
            )
        await conn.execute(
            """INSERT INTO oidc_flows
               (state_hash, nonce_hash, binding_hash, verifier, config_hash, mode, user_id, session_id, epoch, redirect_uri, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                digest(state),
                digest(nonce),
                digest(binding),
                verifier_box,
                current.fingerprint(),
                mode,
                user["id"] if mode == "link" and user else "",
                sid,
                epoch,
                uri,
                (auth.utcnow() + timedelta(seconds=FLOW_SECONDS)).isoformat(),
            ),
        )
        await conn.commit()
    scope = authorization_scope(current, metadata)
    async with http_client.oauth_client(current.clientId, current.clientSecret, uri, scope=scope) as client:
        url, _ = client.create_authorization_url(metadata["authorization_endpoint"], state=state, nonce=nonce, code_verifier=verifier)
    return url, state, binding


def flow_cookie(state: str) -> str:
    return "ms_oidc_" + digest(state)[:16]


def protect_response(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def bind_browser(response: Response, state: str, binding: str) -> Response:
    response.set_cookie(
        flow_cookie(state), binding, max_age=FLOW_SECONDS, httponly=True, secure=auth.request_is_secure(), samesite="Lax", path=CALLBACK_PATH
    )
    return protect_response(response)


async def finish() -> tuple[str, str]:
    state = request.args.get("state", "")
    if not state or len(state) > 256:
        raise OidcError("invalid_state")
    async with auth.connect() as conn:
        flow = await auth.fetchone(conn, "DELETE FROM oidc_flows WHERE state_hash = ? RETURNING *", (digest(state),))
        await conn.commit()  # Ook een mislukte callback kan nooit opnieuw worden gebruikt.
    if not flow or flow["expires_at"] < auth.utcnow().isoformat():
        raise OidcError("invalid_state")
    binding = request.cookies.get(flow_cookie(state), "")
    if not binding or not secrets.compare_digest(digest(binding), flow["binding_hash"]):
        raise OidcError("invalid_browser")
    g.oidc_mode = flow["mode"]
    current = await config()
    if not current.enabled or not auth.auth_enabled() or current.fingerprint() != flow["config_hash"] or await callback_url() != flow["redirect_uri"]:
        raise OidcError("config_changed")
    if request.args.get("error"):
        raise OidcError("provider_denied")
    code = request.args.get("code", "")
    if not code or len(code) > 4096:
        raise OidcError("invalid_code")
    metadata = await discovery(current)
    try:
        verifier = (await auth.secret_box()).decrypt(flow["verifier"].encode("ascii")).decode()
    except InvalidToken:
        raise OidcError("config_changed") from None
    methods = metadata.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
    if not isinstance(methods, list):
        raise OidcError("invalid_provider")
    method = next((name for name in ("client_secret_basic", "client_secret_post") if name in methods), None)
    if not method:
        raise OidcError("invalid_provider")
    async with http_client.oauth_client(current.clientId, current.clientSecret, flow["redirect_uri"]) as client:
        client.token_endpoint_auth_method = method
        try:
            token = await client.fetch_token(metadata["token_endpoint"], code=code, code_verifier=verifier, grant_type="authorization_code")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise OidcError("invalid_token") from None
            raise
        except (OAuthError, OAuth2Error, ValueError):
            raise OidcError("invalid_token") from None
    keys = await read_document(metadata["jwks_uri"])
    claims = await compute.run(validated_claims, token, keys, metadata, current, flow["nonce_hash"])
    async with auth.connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if (await config()).fingerprint() != flow["config_hash"]:
            raise OidcError("config_changed")
        identity = await auth.fetchone(
            conn, "SELECT user_id FROM oidc_identities WHERE issuer = ? AND subject = ?", (current.issuerUrl.rstrip("/"), claims["sub"])
        )
        if flow["mode"] == "link":
            user = await auth.current_user()
            sid, epoch = await auth.current_session()
            if not user or user["id"] != flow["user_id"] or sid != flow["session_id"] or epoch != flow["epoch"]:
                raise OidcError("session_changed")
            if identity and identity["user_id"] != user["id"]:
                raise OidcError("identity_linked")
            try:
                await conn.execute(
                    """INSERT INTO oidc_identities (issuer, subject, user_id, created_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT(issuer, subject) DO NOTHING""",
                    (current.issuerUrl.rstrip("/"), claims["sub"], user["id"], auth.utcnow().isoformat()),
                )
            except sqlite3.IntegrityError:
                raise OidcError("identity_linked") from None
        else:
            if not identity:
                raise OidcError("not_linked")
            user = await auth.fetchone(conn, "SELECT id, username, session_epoch FROM users WHERE id = ?", (identity["user_id"],))
            if not user:
                raise OidcError("not_linked")
        epoch = flow["epoch"] if flow["mode"] == "link" else user["session_epoch"]
        await conn.commit()
    return await auth.create_token(user["id"], user["username"], epoch=epoch), flow["mode"]


ERRORS = {
    "disabled": ("OIDC staat uit.", "OIDC is disabled."),
    "invalid_url": ("Gebruik HTTPS voor OIDC-adressen (HTTP alleen op localhost).", "Use HTTPS for OIDC URLs (HTTP only on localhost)."),
    "invalid_config": ("De OIDC-instellingen zijn ongeldig.", "The OIDC settings are invalid."),
    "incomplete_config": ("Vul issuer-URL, client-ID en client secret in.", "Enter the issuer URL, client ID and client secret."),
    "public_url_required": ("Stel eerst het publieke adres van MealieShopper in.", "Set the public URL of MealieShopper first."),
    "login_required": ("Log eerst lokaal in om OIDC te koppelen.", "Log in locally first to link OIDC."),
    "local_required": ("Behoud een lokaal wachtwoord of passkey als noodtoegang.", "Keep a local password or passkey for recovery."),
    "provider_unavailable": (
        "De OIDC-provider is niet bereikbaar. Probeer later of log lokaal in.",
        "The OIDC provider is unavailable. Try later or log in locally.",
    ),
    "invalid_provider": ("De OIDC-provider gaf een ongeldig antwoord.", "The OIDC provider returned an invalid response."),
    "invalid_issuer": ("De issuer van de provider komt niet overeen.", "The provider issuer does not match."),
    "invalid_token": ("De OIDC-login kon niet worden gecontroleerd.", "The OIDC login could not be verified."),
    "invalid_nonce": ("Deze OIDC-login hoort niet bij deze poging.", "This OIDC login does not belong to this attempt."),
    "invalid_state": (
        "Deze OIDC-poging is verlopen of al gebruikt. Begin opnieuw.",
        "This OIDC attempt has expired or was already used. Start again.",
    ),
    "invalid_browser": ("Open de OIDC-login in dezelfde browser.", "Open the OIDC login in the same browser."),
    "invalid_code": ("De OIDC-provider gaf geen geldige inlogcode.", "The OIDC provider did not return a valid login code."),
    "provider_denied": ("De OIDC-login is geannuleerd of geweigerd.", "The OIDC login was cancelled or denied."),
    "config_changed": ("De OIDC-instellingen zijn gewijzigd. Begin opnieuw.", "The OIDC settings changed. Start again."),
    "session_changed": ("Je sessie is gewijzigd. Log opnieuw in en koppel OIDC opnieuw.", "Your session changed. Log in and link OIDC again."),
    "identity_linked": ("Deze OIDC-identiteit of provider is al gekoppeld.", "This OIDC identity or provider is already linked."),
    "not_linked": (
        "Dit OIDC-account is niet gekoppeld. Log lokaal in en koppel het via Profiel > Beveiliging.",
        "This OIDC account is not linked. Log in locally and link it through Profile > Security.",
    ),
    "group_required": ("Je OIDC-account heeft niet de vereiste groep.", "Your OIDC account does not have the required group."),
    "too_many_attempts": ("Te veel OIDC-pogingen. Probeer over vijf minuten opnieuw.", "Too many OIDC attempts. Try again in five minutes."),
}


def error_message(code: str) -> str:
    return tr(*ERRORS.get(code, ERRORS["invalid_token"]))


def safe_failure(exc: Exception) -> str:
    code = str(exc) if isinstance(exc, OidcError) else "provider_unavailable"
    log.warning("OIDC failed: %s", code)
    return code


async def owner_session() -> bool:
    user = await auth.current_user()
    return bool(user and user["id"] == auth.OWNER_ID)


def same_origin() -> bool:
    origin = request.headers.get("Origin")
    return not origin or origin.rstrip("/") == server_settings.detected_base_url()


def register_routes(app: Quart) -> None:
    starts: throttle.Throttle = throttle.Throttle(STARTS_PER_ADDRESS, FLOW_SECONDS)

    @app.get("/api/server-settings/oidc")
    async def oidc_settings_get():
        if not await owner_session():
            return jsonify({"error": error_message("login_required")}), 403
        try:
            return jsonify(await settings_payload())
        except OidcError as exc:
            return jsonify({"error": error_message(str(exc))}), 400

    @app.put("/api/server-settings/oidc")
    async def oidc_settings_put():
        if not await owner_session() or not same_origin():
            return jsonify({"error": error_message("login_required")}), 403
        body = await request_body.json_object()
        if not body or set(body) - (set(Config.__dataclass_fields__) | {"clearSecret", "resetToEnv", "publicBaseUrl"}):
            return jsonify({"error": error_message("invalid_config")}), 400
        try:
            if "resetToEnv" in body and body["resetToEnv"] is not True:
                raise OidcError("invalid_config")
            if body.get("resetToEnv") is True:
                if set(body) != {"resetToEnv"}:
                    raise OidcError("invalid_config")
                restored = await config(environment_only=True)
                if restored.enabled:
                    await callback_url()
                    await discovery(restored)
                async with auth.connect() as conn:
                    await conn.execute("DELETE FROM app_settings WHERE key IN (?, ?)", (SETTING_CONFIG, SETTING_SECRET))
                    await conn.execute("DELETE FROM oidc_flows")
                    await conn.commit()
                return jsonify(await settings_payload())
            try:
                previous = await config()
            except OidcError:
                previous = Config()  # Een fout in de omgeving mag een expliciete UI-configuratie niet blokkeren.
            values = asdict(previous)
            values.update({key: value for key, value in body.items() if key in Config.__dataclass_fields__})
            if body.get("clientSecret") == "":
                values["clientSecret"] = previous.clientSecret
            if "clearSecret" in body and not isinstance(body["clearSecret"], bool):
                raise OidcError("invalid_config")
            if body.get("clearSecret"):
                values["clientSecret"] = ""
            current = checked_config(values)
            base = None
            if "publicBaseUrl" in body:
                try:
                    base = server_settings.normalize_base_url(body["publicBaseUrl"])
                except ValueError as exc:  # een eigen, vertaalde uitleg
                    return jsonify({"error": str(exc)}), 400
                https_url(base)
            if current.enabled:
                if not auth.auth_enabled() or not (await auth.passkey_count(auth.OWNER_ID) or await auth.password_configured(auth.OWNER_ID)):
                    raise OidcError("local_required")
                if base is None:
                    await callback_url()
                await discovery(current)
            secret = (await auth.secret_box()).encrypt(current.clientSecret.encode()).decode("ascii")
            public = asdict(current)
            del public["clientSecret"]
            async with auth.connect() as conn:
                await conn.execute("BEGIN IMMEDIATE")
                for key, value in ((SETTING_CONFIG, json.dumps(public)), (SETTING_SECRET, secret)):
                    await conn.execute(auth._UPSERT_SETTING_SQL, (key, value, auth.utcnow().isoformat()))
                if base is not None:
                    await conn.execute(auth._UPSERT_SETTING_SQL, (server_settings.SETTING_BASE_URL, base, auth.utcnow().isoformat()))
                await conn.execute("DELETE FROM oidc_flows")
                await conn.commit()
            return jsonify(await settings_payload())
        except (OidcError, httpx.HTTPError) as exc:
            code = safe_failure(exc)
            return jsonify({"error": error_message(code)}), 400
        except ValueError:
            log.warning("De OIDC-instellingen zijn niet opgeslagen", exc_info=True)
            return jsonify({"error": error_message("invalid_config")}), 400

    @app.get("/api/auth/oidc/start")
    async def oidc_start():
        try:
            # Een browser waarop al eens iemand inlogde telt niet mee: achter een proxy kan iedereen hetzelfde adres hebben.
            if not await auth.known_device() and not starts.allow(forwarded.address_group(request.remote_addr)):
                raise OidcError("too_many_attempts")
            url, state, binding = await begin("login")
            return bind_browser(redirect(url), state, binding)
        except (OidcError, httpx.HTTPError, OAuthError) as exc:
            code = safe_failure(exc)
            return protect_response(redirect("/?oidcError=" + code))

    @app.post("/api/auth/oidc/link")
    async def oidc_link():
        if request.headers.get("X-OIDC-Action") != "link" or not same_origin():
            return jsonify({"error": error_message("login_required")}), 403
        if refused := await auth_password.confirm_identity((await request_body.json_object()).get("confirm")):
            return refused
        try:
            url, state, binding = await begin("link")
            return bind_browser(jsonify({"url": url}), state, binding)
        except (OidcError, httpx.HTTPError, OAuthError) as exc:
            return jsonify({"error": error_message(safe_failure(exc))}), 400

    @app.delete("/api/auth/oidc/identity")
    async def oidc_unlink():
        user = await auth.current_user()
        if not user or request.headers.get("X-OIDC-Action") != "unlink" or not same_origin():
            return jsonify({"error": error_message("login_required")}), 403
        if not (await auth.passkey_count(user["id"]) or await auth.password_configured(user["id"])):
            return jsonify({"error": error_message("local_required")}), 400
        body = await request_body.json_object()
        if not isinstance(body.get("issuer"), str):
            return jsonify({"error": error_message("invalid_config")}), 400
        async with auth.connect() as conn:
            await conn.execute("DELETE FROM oidc_identities WHERE user_id = ? AND issuer = ?", (user["id"], body["issuer"]))
            await conn.execute("DELETE FROM oidc_flows WHERE user_id = ?", (user["id"],))
            await conn.commit()
        return jsonify({"status": "ok"})

    @app.get(CALLBACK_PATH)
    async def oidc_callback():
        try:
            token, mode = await finish()
            response = redirect("/profile/security?oidcLinked=1" if mode == "link" else "/")
            auth.set_session_cookie(response, token)
            payload = await auth.verify_token(token)
            if payload:
                await auth.remember_device(response, payload["sub"])
        except (OidcError, httpx.HTTPError, OAuthError, JoseError) as exc:
            path = "/profile/security" if getattr(g, "oidc_mode", "") == "link" else "/"
            response = redirect(path + "?oidcError=" + safe_failure(exc))
        state = request.args.get("state", "")
        response.delete_cookie(flow_cookie(state), path=CALLBACK_PATH, secure=auth.request_is_secure(), samesite="Lax")
        return protect_response(response)
