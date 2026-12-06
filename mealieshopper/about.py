"""Versie van deze installatie en de componenten en integraties die MealieShopper gebruikt.

Het versienummer (vX.Y.Z) staat in het bestand VERSION in de hoofdmap en wordt bij een release
verhoogd. De commit komt uit de build van de Docker-image (build-argument GIT_COMMIT, in de
omgeving als MEALIESHOPPER_COMMIT); bij lokaal draaien uit git zelf. Het kanaal (stabiel of beta)
volgt de image-tag uit MEALIESHOPPER_TAG, dezelfde waarde als in docker-compose.yml. De versies van de Python-pakketten
worden live uit de installatie gelezen, zodat ze altijd kloppen.
"""

from __future__ import annotations

import asyncio
import platform
import sqlite3
import subprocess
from functools import lru_cache
from importlib import metadata
from os import environ
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
COFFEE_URL = "https://buymeacoffee.com/flux76"
REPO_URL = "https://github.com/helmerzNL/MealieShopper"

# (id, groep, naam, pakket in pip, vaste versie, licentie, website)
COMPONENTS: list[tuple[str, str, str, str | None, str | None, str | None, str]] = [
    ("mealie", "integrations", "Mealie", None, None, None, "https://mealie.io"),
    ("ah", "integrations", "Albert Heijn", None, None, None, "https://www.ah.nl"),
    ("allerhande", "integrations", "Allerhande", None, None, None, "https://www.ah.nl/allerhande"),
    ("picnic", "integrations", "Picnic", None, None, None, "https://picnic.app"),
    ("jumbo", "integrations", "Jumbo", None, None, None, "https://www.jumbo.com"),
    ("crisp", "integrations", "Crisp", None, None, None, "https://crisp.nl"),
    ("lidl", "integrations", "Lidl", None, None, None, "https://www.lidl.nl"),
    ("aldi", "integrations", "Aldi", None, None, None, "https://www.aldi.nl"),
    ("webauthn", "integrations", "WebAuthn (passkeys)", None, None, None, "https://www.w3.org/TR/webauthn-2/"),
    ("totp", "integrations", "TOTP (RFC 6238)", None, None, None, "https://www.rfc-editor.org/rfc/rfc6238"),
    ("webpush", "integrations", "Web Push (RFC 8030)", None, None, None, "https://www.rfc-editor.org/rfc/rfc8030"),
    ("python", "server", "Python", None, "python", "PSF-2.0", "https://www.python.org"),
    ("quart", "server", "Quart", "Quart", None, "MIT", "https://quart.palletsprojects.com"),
    ("flask", "server", "Flask", "Flask", None, "BSD-3-Clause", "https://flask.palletsprojects.com"),
    ("werkzeug", "server", "Werkzeug", "Werkzeug", None, "BSD-3-Clause", "https://werkzeug.palletsprojects.com"),
    ("hypercorn", "server", "Hypercorn", "hypercorn", None, "MIT", "https://hypercorn.readthedocs.io"),
    ("pyjwt", "server", "PyJWT", "PyJWT", None, "MIT", "https://pyjwt.readthedocs.io"),
    ("authlib", "server", "Authlib", "Authlib", None, "BSD-3-Clause", "https://authlib.org"),
    ("joserfc", "server", "joserfc", "joserfc", None, "BSD-3-Clause", "https://jose.authlib.org"),
    ("cryptography", "server", "cryptography", "cryptography", None, "Apache-2.0 OR BSD-3-Clause", "https://cryptography.io"),
    ("cbor2", "server", "cbor2", "cbor2", None, "MIT", "https://github.com/agronholm/cbor2"),
    ("pywebauthn", "server", "py_webauthn", "webauthn", None, "BSD-3-Clause", "https://github.com/duo-labs/py_webauthn"),
    ("pyasn1", "server", "pyasn1", "pyasn1", None, "BSD-2-Clause", "https://github.com/pyasn1/pyasn1"),
    ("pyasn1modules", "server", "pyasn1-modules", "pyasn1_modules", None, "BSD-2-Clause", "https://github.com/pyasn1/pyasn1-modules"),
    ("pyopenssl", "server", "pyOpenSSL", "pyOpenSSL", None, "Apache-2.0", "https://pyopenssl.org"),
    ("httpx", "server", "HTTPX", "httpx", None, "BSD-3-Clause", "https://www.python-httpx.org"),
    ("aiosqlite", "server", "aiosqlite", "aiosqlite", None, "MIT", "https://github.com/omnilib/aiosqlite"),
    ("pillow", "server", "Pillow", "Pillow", None, "MIT-CMU", "https://pillow.readthedocs.io"),
    ("pyvapid", "server", "py-vapid", "py-vapid", None, "MPL-2.0", "https://github.com/web-push-libs/vapid"),
    ("httpece", "server", "http-ece", "http-ece", None, "MIT", "https://github.com/web-push-libs/encrypted-content-encoding"),
    ("sqlite", "server", "SQLite", None, "sqlite", "Public domain", "https://sqlite.org"),
    ("mdi", "interface", "Material Design Icons", None, "7.4.47", "Apache-2.0", "https://pictogrammers.com/library/mdi/"),
    ("qrcode", "interface", "qrcode-generator", None, "2.0.4", "MIT", "https://github.com/kazuhikoarase/qrcode-generator"),
    ("inter", "interface", "Inter", None, None, "OFL-1.1", "https://rsms.me/inter/"),
    ("manrope", "interface", "Manrope", None, None, "OFL-1.1", "https://github.com/sharanda/manrope"),
]


def read_version() -> str:
    configured = environ.get("MEALIESHOPPER_VERSION", "").strip()
    if configured:
        return configured.lstrip("vV")
    try:
        text = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text.lstrip("vV") or "0.0.0"


@lru_cache(maxsize=1)
def version() -> str:
    """`read_version`, een keer gelezen: VERSION en MEALIESHOPPER_VERSION veranderen niet zolang de app draait. Voor de
    User-Agent en de ETag van elk verzoek, zonder dat elk verzoek het bestand leest."""
    return read_version()


def read_commit() -> str:
    """De commit van deze build. Kan `git` starten, dus vanaf de event loop alleen via `build_info` (in een thread)."""
    configured = environ.get("MEALIESHOPPER_COMMIT", "").strip()
    if configured and configured.lower() != "unknown":
        return configured[:7]
    if not (ROOT / ".git").exists():
        return ""
    try:
        result = subprocess.run(["git", "rev-parse", "--short=7", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def read_tag() -> str:
    """De image-tag van deze installatie (MEALIESHOPPER_TAG: latest, beta, 2.70.0-beta, ...)."""
    return environ.get("MEALIESHOPPER_TAG", "").strip()


def build_channel() -> str:
    """ "beta" als de tag een beta-build aanwijst, anders "stable"."""
    return "beta" if "beta" in read_tag().lower() else "stable"


_build_info: dict[str, str] | None = None


async def build_info() -> dict[str, str]:
    """Versie, commit en label, een keer bepaald. `read_commit` loopt in een thread: `git` mag de event loop niet vasthouden."""
    global _build_info
    if _build_info is None:
        commit: str = await asyncio.to_thread(read_commit)
        number: str = read_version()
        _build_info = {"version": number, "commit": commit, "label": f"v{number}" + (f" ({commit})" if commit else "")}
    return _build_info


async def build_commit() -> str:
    """De commit van deze build, voor de ETag van /api/offers: twee builds van dezelfde versie geven anders dezelfde ETag, en een
    browser houdt na een deploy de oude lijst vast."""
    return (await build_info())["commit"]


def reset() -> None:
    """Vergeet de bewaarde versie en build (tests)."""
    global _build_info
    _build_info = None
    version.cache_clear()


def _component_version(package: str | None, fixed: str | None) -> str:
    if fixed == "python":
        return platform.python_version()
    if fixed == "sqlite":
        return sqlite3.sqlite_version
    if fixed:
        return fixed
    if package:
        try:
            return metadata.version(package)
        except metadata.PackageNotFoundError:
            return ""
    return ""


async def about() -> dict[str, Any]:
    return {
        **await build_info(),
        "channel": build_channel(),
        "coffeeUrl": COFFEE_URL,
        "repoUrl": REPO_URL,
        "components": [
            {
                "id": ident,
                "group": group,
                "name": name,
                "version": _component_version(package, fixed),
                "license": license_name or "",
                "url": url,
            }
            for ident, group, name, package, fixed, license_name, url in COMPONENTS
        ],
    }
