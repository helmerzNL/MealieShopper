"""HTTP-kant van de MCP-server: /mcp, de OAuth-endpoints en het beheer ervan in de app."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from itsdangerous import BadSignature, URLSafeTimedSerializer
from quart import Quart, Response, jsonify, make_response, redirect, render_template, request

from . import audit, auth, forwarded, mcp, oauth, server_settings, throttle
from .i18n import current_lang, tr

CORS_PATHS = ("/mcp", "/oauth/register", "/oauth/token", "/oauth/revoke", "/.well-known/")
MAX_BODY = 1_000_000


def _json(payload: Any, status: int = 200, **headers: str) -> Response:
    response = jsonify(payload)
    response.status_code = status
    for key, value in headers.items():
        response.headers[key.replace("_", "-")] = value
    return response


def register_routes(app: Quart, base_url: Callable[[], Awaitable[str]]) -> None:
    registrations: throttle.Throttle = throttle.Throttle(oauth.REGISTRATIONS_PER_ADDRESS, oauth.REGISTRATION_PERIOD)
    app.jinja_env.globals["tr"] = tr
    app.jinja_env.globals["lang"] = current_lang

    async def mcp_url() -> str:
        return f"{await base_url()}/mcp"

    async def serializer() -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(await auth.signing_secret(), salt="mealieshopper-oauth-authorize")

    async def unavailable_text() -> str:
        _, reason = await mcp.enabled()
        return (
            tr("De MCP-server staat uit.", "The MCP server is turned off.")
            if reason == "disabled"
            else tr(
                "De MCP-server werkt alleen als inloggen aanstaat. Stel eerst een passkey of wachtwoord in.",
                "The MCP server only works when login is turned on. Set up a passkey or password first.",
            )
        )

    async def unavailable() -> Response:
        return _json({"error": await unavailable_text()}, 404)

    @app.after_request
    async def cors(response: Response) -> Response:
        # Token, registratie en MCP draaien zonder cookies: een webpagina (zoals de MCP Inspector) mag ze lezen.
        if request.path.startswith(CORS_PATHS):
            response.headers["Access-Control-Allow-Origin"] = "*"
            response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, Mcp-Protocol-Version, Mcp-Session-Id"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
            response.headers["Access-Control-Expose-Headers"] = "WWW-Authenticate"
        return response

    # --- metadata (RFC 9728 en RFC 8414) ---------------------------------------------------------

    @app.route("/.well-known/oauth-protected-resource", methods=["GET", "OPTIONS"])
    @app.route("/.well-known/oauth-protected-resource/mcp", methods=["GET", "OPTIONS"])
    async def protected_resource():
        if request.method == "OPTIONS":
            return "", 204
        if not (await mcp.enabled())[0]:
            return await unavailable()
        return _json(
            {
                "resource": await mcp_url(),
                "authorization_servers": [await base_url()],
                "scopes_supported": [oauth.SCOPE],
                "bearer_methods_supported": ["header"],
                "resource_name": "MealieShopper",
            }
        )

    @app.route("/.well-known/oauth-authorization-server", methods=["GET", "OPTIONS"])
    async def authorization_server():
        if request.method == "OPTIONS":
            return "", 204
        if not (await mcp.enabled())[0]:
            return await unavailable()
        base = await base_url()
        return _json(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "revocation_endpoint": f"{base}/oauth/revoke",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": [oauth.SCOPE],
            }
        )

    # --- OAuth ------------------------------------------------------------------------------------

    def oauth_error(exc: oauth.OAuthError) -> Response:
        return _json(
            {"error": exc.code, "error_description": exc.description},
            exc.status,
            Cache_Control="no-store",
            Pragma="no-cache",
        )

    async def form_or_json() -> dict[str, str]:
        if request.is_json:
            data = await request.get_json(silent=True)
            return {str(k): v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}
        return (await request.form).to_dict()

    @app.route("/oauth/register", methods=["POST", "OPTIONS"])
    async def oauth_register():
        if request.method == "OPTIONS":
            return "", 204
        if not (await mcp.enabled())[0]:
            return await unavailable()
        metadata = await request.get_json(silent=True)
        if not isinstance(metadata, dict):
            return oauth_error(oauth.OAuthError("invalid_client_metadata", "Stuur een JSON-object"))
        if not registrations.allow(forwarded.address_group(request.remote_addr)):
            return oauth_error(oauth.OAuthError("temporarily_unavailable", "Te veel aanmeldingen vanaf dit adres; probeer het later opnieuw", 429))
        try:
            return _json(await oauth.register_client(metadata), 201, Cache_Control="no-store")
        except oauth.OAuthError as exc:
            return oauth_error(exc)

    def redirect_with(uri: str, **params: str) -> Response:
        parts = urlsplit(uri)
        query = parse_qsl(parts.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v]
        return redirect(urlunsplit(parts._replace(query=urlencode(query))), 302)

    async def error_page(message: str, status: int = 400) -> Response:
        response = await make_response(await render_template("oauth.html", error=message, base=await base_url()), status)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/oauth/authorize")
    async def oauth_authorize():
        if not (await mcp.enabled())[0]:
            return await error_page(await unavailable_text(), 404)
        params = request.args.to_dict()
        try:
            info = await oauth.check_authorize_request(params, await mcp_url())
        except oauth.OAuthError as exc:
            return await error_page(exc.description)
        if info["error"]:
            return redirect_with(
                info["redirect_uri"], error=info["error"].code, error_description=info["error"].description, state=info["state"], iss=await base_url()
            )
        user = await auth.current_user()
        if not user:
            return redirect("/?" + urlencode({"next": request.full_path.rstrip("?")}), 302)
        await oauth.begin_consent(info["client"]["client_id"])
        signed = (await serializer()).dumps(
            {k: info[k] for k in ("redirect_uri", "state", "code_challenge", "resource")}
            | {"client_id": info["client"]["client_id"], "user_id": user["id"]}
        )
        response = await make_response(
            await render_template(
                "oauth.html", error="", client=info["client"]["name"], signed=signed, base=await base_url(), username=user["username"]
            )
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return response

    @app.post("/oauth/authorize")
    async def oauth_authorize_decision():
        if not (await mcp.enabled())[0]:
            return await error_page(await unavailable_text(), 404)
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.host:
            return await error_page(tr("Dit verzoek komt niet van deze pagina.", "This request did not come from this page."), 403)
        user = await auth.current_user()
        if not user:
            return await error_page(tr("Je bent niet ingelogd.", "You are not logged in."), 401)
        try:
            data = (await serializer()).loads((await request.form).get("request", ""), max_age=600)
        except BadSignature:
            return await error_page(
                tr("Dit verzoek is verlopen. Begin opnieuw vanuit de app.", "This request has expired. Start again from the app.")
            )
        if data.get("user_id") != user["id"]:  # tussendoor als iemand anders ingelogd
            return await error_page(
                tr(
                    "Je bent ondertussen als iemand anders ingelogd. Begin opnieuw vanuit de app.",
                    "You are now logged in as someone else. Start again from the app.",
                ),
                403,
            )
        client = await oauth.get_client(data["client_id"])
        if not client or data["redirect_uri"] not in client["redirect_uris"]:
            return await error_page(tr("Onbekende app.", "Unknown app."))
        if (await request.form).get("decision") != "allow":
            return redirect_with(data["redirect_uri"], error="access_denied", state=data["state"], iss=await base_url())
        code = await oauth.issue_code(user["id"], data["client_id"], data["redirect_uri"], data["code_challenge"], data["resource"])
        return redirect_with(data["redirect_uri"], code=code, state=data["state"], iss=await base_url())

    @app.route("/oauth/token", methods=["POST", "OPTIONS"])
    async def oauth_token():
        if request.method == "OPTIONS":
            return "", 204
        if not (await mcp.enabled())[0]:
            return await unavailable()
        try:
            return _json(await oauth.token_request(await form_or_json(), await mcp_url()), Cache_Control="no-store", Pragma="no-cache")
        except oauth.OAuthError as exc:
            return oauth_error(exc)

    @app.route("/oauth/revoke", methods=["POST", "OPTIONS"])
    async def oauth_revoke():
        if request.method == "OPTIONS":
            return "", 204
        await oauth.revoke_token((await form_or_json()).get("token", ""))
        return "", 200

    # --- MCP ---------------------------------------------------------------------------------------

    async def unauthorized(invalid: bool) -> Response:
        challenge = f'Bearer resource_metadata="{await base_url()}/.well-known/oauth-protected-resource"'
        if invalid:
            challenge += ', error="invalid_token"'
        return _json({"error": "unauthorized"}, 401, WWW_Authenticate=challenge)

    @app.route("/mcp", methods=["POST", "GET", "DELETE", "OPTIONS"])
    async def mcp_endpoint():
        if request.method == "OPTIONS":
            return "", 204
        if not (await mcp.enabled())[0]:
            return await unavailable()
        if request.method != "POST":
            return _json({"error": "Method not allowed"}, 405, Allow="POST")  # geen streams en geen sessies
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header[:7].lower() == "bearer " else ""
        identity = await oauth.verify_access_token(token, await mcp_url()) if token else None
        if not identity:
            await audit.mcp_rejected(401, "unauthorized", header_present=bool(token), anonymous=True)
            return await unauthorized(bool(token))
        version = request.headers.get("Mcp-Protocol-Version")
        if version and version not in mcp.SUPPORTED_PROTOCOLS:
            await audit.mcp_rejected(400, f"unsupported protocol {version}")
            return _json({"error": f"Unsupported MCP protocol version: {version}"}, 400)
        if (request.content_length or 0) > MAX_BODY:
            await audit.mcp_rejected(413, "request too large")
            return _json({"error": "Request too large"}, 413)
        try:
            message = json.loads(await request.get_data(as_text=True))
        except ValueError:
            await audit.mcp_rejected(400, "parse error")
            return _json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)

        async def handle(item: Any) -> dict[str, Any] | None:
            return await audit.mcp_message(item, mcp.handle_message, identity)

        if isinstance(message, list):
            replies: list[dict[str, Any]] = []
            for item in message:
                reply = await handle(item)
                if reply is not None:
                    replies.append(reply)
            return _json(replies) if replies else Response(status=202)
        reply = await handle(message)
        return _json(reply) if reply is not None else Response(status=202)

    # --- beheer in de app (achter de gewone inlog) ---------------------------------------------------

    @app.get("/api/mcp/status")
    async def mcp_status():
        on, reason = await mcp.enabled()
        base = await base_url()
        host = urlsplit(base).hostname or ""
        return jsonify(
            {
                "enabled": on,
                "reason": reason,
                "canConfigure": await auth.is_owner(),
                "url": f"{base}/mcp",
                "secure": base.startswith("https://") or host in oauth.LOOPBACK_HOSTS,
                "apps": await oauth.connected_apps(await auth.acting_user_id()) if on else [],
                "tools": await server_settings.tools_payload(),
            }
        )

    @app.delete("/api/mcp/apps/<client_id>")
    async def mcp_revoke_app(client_id: str):
        if not await oauth.revoke_app(await auth.acting_user_id(), client_id):
            return jsonify({"error": tr("App niet gevonden.", "App not found.")}), 404
        return jsonify({"status": "ok"})
