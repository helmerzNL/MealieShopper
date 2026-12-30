"""De eerste start: wie mag de beveiliging van een nieuwe installatie instellen?

Zolang er geen manier is om in te loggen, stelt de eerste bezoeker de beheerder in of kiest hij voor "zonder beveiliging".
Vanaf een adres op het eigen netwerk gaat dat zonder extra stap. Komt het verzoek van een openbaar adres, dan vraagt de app de
installatiecode, die alleen in het log van de server staat. Een installatie die al een inlogmethode heeft, of bewust zonder
beveiliging draait, vraagt nooit om een code. Na een fabrieksreset is het weer een nieuwe installatie, met een nieuwe code.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from typing import Any

from quart import Response, jsonify, request

from . import auth, auth_password, forwarded
from .i18n import tr

log: logging.Logger = logging.getLogger(__name__)

SETTING_CODE = "SETUP_CODE"  # versleuteld in app_settings, weg zodra de beveiliging is ingesteld
CODE_LENGTH = 12
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # geen 0/O en 1/I

_announced: set[str] = set()  # de codes die dit proces al in het log zette


async def pending() -> bool:
    """Of deze installatie nog geen beveiliging heeft (en er ook niet bewust van afzag)."""
    return auth.auth_enabled() and not await auth.credentials_exist() and await auth.auth_mode() != "none"


async def setup_code() -> str:
    """De installatiecode; de eerste aanroep maakt hem."""
    code: str = await auth.get_secret(SETTING_CODE)
    if code:
        return code
    raw: str = "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LENGTH))
    encrypted: str = (await auth.secret_box()).encrypt(raw.encode("ascii")).decode("ascii")
    async with auth.connect() as conn:
        # Een onleesbare code (een andere sleutel) maakt plaats. Van twee verzoeken tegelijk telt de eerste.
        await conn.execute("BEGIN IMMEDIATE")
        row = await auth.fetchone(conn, "SELECT value FROM app_settings WHERE key = ?", (SETTING_CODE,))
        if row is None or not await _readable(str(row["value"])):
            await conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)", (SETTING_CODE, encrypted, auth.utcnow().isoformat())
            )
        await conn.commit()
    return await auth.get_secret(SETTING_CODE)


async def _readable(value: str) -> bool:
    try:
        return bool((await auth.secret_box()).decrypt(value.encode("ascii")))
    except (auth.InvalidToken, ValueError):
        return False


def shown(code: str) -> str:
    """De code zoals hij in het log staat, in groepjes van vier."""
    return "-".join(code[i : i + 4] for i in range(0, len(code), 4))


async def announce() -> None:
    """Zet de installatiecode een keer per proces in het log, zolang de beveiliging nog niet is ingesteld."""
    if not await pending():
        return
    code: str = await setup_code()
    if code in _announced:
        return
    _announced.add(code)
    log.warning(
        "MealieShopper heeft nog geen beveiliging. Stel die in vanaf je eigen netwerk, of gebruik vanaf een openbaar adres "
        "deze installatiecode / No security set up yet. Do so from your own network, or use this setup code from a public address: %s",
        shown(code),
    )


def _from_own_network() -> bool:
    """Of het verzoek van het eigen netwerk komt. Een proxy die wel het schema of de host doorgeeft maar niet het adres van de
    bezoeker, laat dat in het midden: dan telt het als openbaar."""
    headers = request.headers
    if not headers.get("X-Forwarded-For") and (headers.get("X-Forwarded-Proto") or headers.get("X-Forwarded-Host")):
        return False
    return forwarded.is_local_address(request.remote_addr)


async def code_required() -> bool:
    """Of dit verzoek de installatiecode moet meesturen. Zo ja, dan staat de code in het log."""
    if not await pending() or _from_own_network():
        return False
    await announce()
    return True


async def refuse(body: dict[str, Any]) -> auth_password.ErrorReply | None:
    """None als dit verzoek de beveiliging mag instellen, anders het foutantwoord."""
    if not await code_required():
        return None
    given: str = "".join(ch for ch in str(body.get("setupCode") or "").upper() if ch.isalnum())
    limits = [auth_password.Limit(f"installatie:{forwarded.address_group(request.remote_addr)}", auth_password.ATTEMPTS_PER_WINDOW)]
    async with auth_password.attempt_lock():
        if await auth_password.locked_seconds(limits):
            return await auth_password.too_many(limits)
        if given and hmac.compare_digest(given.encode("utf-8"), (await setup_code()).encode("ascii")):
            return None
        if given:
            await auth_password.register_failure(limits)
    return _code_reply(bool(given))


def _code_reply(wrong: bool) -> tuple[Response, int]:
    text: str = (
        tr(
            "Deze installatiecode klopt niet. Kijk in het log van de server (bij Docker: docker logs).",
            "This setup code is incorrect. Check the server log (with Docker: docker logs).",
        )
        if wrong
        else tr(
            "Vul de installatiecode in. Die staat in het log van de server (bij Docker: docker logs).",
            "Enter the setup code. You can find it in the server log (with Docker: docker logs).",
        )
    )
    return jsonify({"error": text, "setupCodeRequired": True}), 403


async def finish() -> None:
    """De beveiliging is gekozen: de installatiecode vervalt."""
    await auth.delete_secret(SETTING_CODE)
