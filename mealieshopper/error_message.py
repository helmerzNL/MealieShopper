"""De tekst van een fout die de gebruiker te zien krijgt.

Een melding van Mealie, een winkel of de app zelf helpt de gebruiker verder en blijft staan. Een fout van de database of het
bestandssysteem noemt paden en tabellen, en een programmeerfout zegt een gebruiker niets: die staan alleen in het logboek.
"""

from __future__ import annotations

import sqlite3

import httpx

from . import audit, auth
from .i18n import tr

# Fouten in de code of in de vorm van een antwoord. Een eigen melding is een gewone LookupError, ValueError of RuntimeError.
_INTERNAL: tuple[type[BaseException], ...] = (KeyError, IndexError, TypeError, AttributeError, NameError, AssertionError, httpx.HTTPStatusError)


def storage() -> str:
    return tr(
        "Auth database is niet bereikbaar. Controleer MEALIESHOPPER_DATA_DIR en de /data volume mount/rechten.",
        "The auth database is not reachable. Check MEALIESHOPPER_DATA_DIR and the /data volume mount and permissions.",
    )


def shown(exc: BaseException) -> str:
    """De tekst van `exc` voor de gebruiker, of niets als die alleen in het logboek hoort (dan toont de aanroeper zijn eigen tekst).

    Een OSError van het systeem heeft een `errno`. Een OSError die de app zelf met een tekst geeft, heeft die niet."""
    if isinstance(exc, sqlite3.Error) or (isinstance(exc, OSError) and exc.errno is not None):
        return storage()
    if isinstance(exc, _INTERNAL):
        return ""
    return audit.redact_text(str(exc)).replace(str(auth.data_dir()), "/data")
