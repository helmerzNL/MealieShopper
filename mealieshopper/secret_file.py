"""`secret.key` op schijf: in een keer compleet aanmaken, en alleen leesbaar voor de eigenaar.

De inhoud komt uit `auth.master_secret`. Een bestand van een oudere versie of uit een teruggezette kopie kan ruimere rechten
hebben: die gaan bij het lezen naar 0600 als het bestandssysteem dat toelaat. Lukt dat niet (Unraid, SMB, een alleen-lezen
mount), dan werkt de app gewoon verder.
"""

from __future__ import annotations

import logging
import os
import stat
import tempfile
from pathlib import Path

log: logging.Logger = logging.getLogger(__name__)

# Het bestand in aanbouw. De fabrieksreset ruimt het op als het proces net daar hard stopte (factory_reset.STAGED_PREFIXES).
STAGE_PREFIX = ".secret-"


def create(path: Path, secret: str) -> bool:
    """Zet `secret` in een nieuw bestand `path` met rechten 0600. False als er al een bestand was: dat blijft zoals het is.

    Eerst compleet in een tijdelijk bestand in dezelfde map, dan een harde link naar de echte naam. Die lukt alleen als de naam
    nog vrij is, dus een andere werker ziet nooit een half bestand en overschrijft er ook geen. Kent het bestandssysteem geen
    harde links (exFAT, sommige netwerkschijven), dan maakt `O_EXCL` het bestand aan, zoals voorheen."""
    descriptor, name = tempfile.mkstemp(prefix=STAGE_PREFIX, dir=path.parent)  # mkstemp maakt het met 0600
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            _write(handle, secret)
        try:
            os.link(name, path)
        except FileExistsError:
            return False
        except OSError:
            return _create_exclusive(path, secret)
        return True
    finally:
        Path(name).unlink(missing_ok=True)


def _write(handle, secret: str) -> None:
    handle.write(secret)
    handle.flush()
    os.fsync(handle.fileno())  # zonder dit bestand is de database onleesbaar: niet alleen in de cache van het systeem


def _create_exclusive(path: Path, secret: str) -> bool:
    try:
        descriptor: int = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        _write(handle, secret)
    return True


def tighten(path: Path) -> None:
    """Haal de rechten van groep en anderen van een bestaand bestand af. Een symlink blijft zoals hij is, en een fout ook."""
    try:
        info: os.stat_result = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_mode & 0o077:
            path.chmod(0o600)
    except OSError as exc:
        log.warning("Kon de rechten van %s niet beperken tot de eigenaar (%s); de app werkt gewoon verder.", path, exc)
