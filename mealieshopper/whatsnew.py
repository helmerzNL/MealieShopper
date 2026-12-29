"""Wat is er nieuw: wat er per versie veranderde, in de taal van wie het vraagt.

Elke versie heeft een bestand `changelog/<X.Y.Z>.json`, geschreven door de pull request die de versie ophoogt, met korte teksten in
het Nederlands en het Engels voor wie de app gebruikt. Het bestand zit in de image; er gaat dus geen aanvraag naar GitHub en niets
over deze installatie naar buiten. `CHANGELOG.md` blijft de uitgebreide tekst voor de GitHub release.

Een versie waar een gebruiker niets van merkt, heeft een leeg lijstje (`"entries": []`) en staat niet in het antwoord. Een bestand
dat niet te lezen is, wordt overgeslagen met een regel in de log: de app start altijd. `tests/test_whatsnew.py` keurt elk bestand.
Volgt shared/guidelines/whats-new.md van Flux76HQ/App-Guidance.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any

from . import about
from .i18n import LANGUAGES, current_lang

DIRECTORY = about.ROOT / "changelog"
TYPES = ("new", "improved", "fix")
MAX_LENGTH = 300
VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")

log = logging.getLogger(__name__)
_releases: list[dict[str, Any]] | None = None


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def problems(name: str, data: Any) -> list[str]:
    """Wat er mis is met een bestand (`name` zonder .json); een lege lijst als het goed is."""
    if not isinstance(data, dict) or set(data) != {"version", "date", "entries"}:
        return ["verwacht precies de velden version, date en entries"]
    found: list[str] = []
    if not VERSION.fullmatch(name) or data["version"] != name:
        found.append("version moet gelijk zijn aan de bestandsnaam (X.Y.Z)")
    try:
        if date.fromisoformat(data["date"]).isoformat() != data["date"]:
            raise ValueError
    except (TypeError, ValueError):
        found.append("date moet JJJJ-MM-DD zijn")
    if not isinstance(data["entries"], list):
        return [*found, "entries moet een lijst zijn"]
    for number, entry in enumerate(data["entries"], 1):
        if not isinstance(entry, dict) or set(entry) != {"type", *LANGUAGES}:
            found.append(f"regel {number}: verwacht precies type, {' en '.join(LANGUAGES)}")
            continue
        if entry["type"] not in TYPES:
            found.append(f"regel {number}: type moet {', '.join(TYPES)} zijn")
        for lang in LANGUAGES:
            text = entry[lang]
            if not isinstance(text, str) or not text.strip() or text != text.strip() or not text.isprintable() or len(text) > MAX_LENGTH:
                found.append(f"regel {number}: {lang} moet één regel tekst zijn, hooguit {MAX_LENGTH} tekens")
            elif re.search(r"<[a-zA-Z/!]|\*\*|`|\]\(", text):
                found.append(f"regel {number}: {lang} mag geen HTML of Markdown bevatten")
    return found


def load(directory: Path) -> list[dict[str, Any]]:
    """De versies uit de map, nieuwste eerst, zonder de versies waar niets over te melden is."""
    releases: list[dict[str, Any]] = []
    for path in directory.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Changelogbestand %s is niet te lezen en wordt overgeslagen: %s", path.name, exc)
            continue
        if found := problems(path.stem, data):
            log.warning("Changelogbestand %s klopt niet en wordt overgeslagen: %s", path.name, "; ".join(found))
        elif data["entries"]:
            releases.append(data)
    return sorted(releases, key=lambda release: _key(release["version"]), reverse=True)


def select(releases: list[dict[str, Any]], current: str, since: str, limit: str, lang: str) -> list[dict[str, Any]]:
    """De versies na `since` tot en met `current`, hooguit `limit`. Een `since` of `limit` die niet klopt, telt niet mee."""
    if VERSION.fullmatch(current):
        releases = [release for release in releases if _key(release["version"]) <= _key(current)]
    if VERSION.fullmatch(since):
        releases = [release for release in releases if _key(release["version"]) > _key(since)]
    if re.fullmatch(r"[1-9][0-9]{0,5}", limit):
        releases = releases[: int(limit)]
    return [
        {
            "version": release["version"],
            "date": release["date"],
            "entries": [{"type": entry["type"], "text": entry[lang]} for entry in release["entries"]],
        }
        for release in releases
    ]


async def answer(since: str = "", limit: str = "") -> dict[str, Any]:
    """Het antwoord van /api/whats-new. De bestanden veranderen niet zolang de app draait, dus ze worden één keer gelezen."""
    global _releases
    if _releases is None:
        _releases = await asyncio.to_thread(load, DIRECTORY)
    current = about.version()
    return {"current": current, "versions": select(_releases, current, since.strip(), limit.strip(), current_lang())}


def reset() -> None:
    """Vergeet de gelezen bestanden (tests)."""
    global _releases
    _releases = None
