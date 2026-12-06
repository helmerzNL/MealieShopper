"""De laatst gedetecteerde storing per winkelonderdeel, zonder antwoorden of accountgegevens.

Alleen echte connectoracties tellen, niet het lezen van lokale data of de status. De toestand leeft in het
proces: na een herstart wordt een storing bij de volgende mislukte actie opnieuw vastgesteld.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import ParamSpec, TypeVar

import httpx

log = logging.getLogger(__name__)
P = ParamSpec("P")
T = TypeVar("T")


@dataclass(frozen=True)
class Outage:
    reason: str
    revision: int


_outages: dict[tuple[str, str], Outage] = {}
_revision = 0
_epochs: dict[str, int] = {}
_active: ContextVar[frozenset[str]] = ContextVar("connector_status_active", default=frozenset())


class NotLinked(RuntimeError):
    """Geen ingestelde koppeling: geen gedetecteerde storing."""


def _reason(exc: Exception, authenticated: bool, auth_errors: tuple[type[Exception], ...]) -> str:
    cause: BaseException | None = exc
    while cause is not None:
        if authenticated and isinstance(cause, auth_errors):
            return "auth"
        if isinstance(cause, httpx.TransportError):
            return "unreachable"
        cause = cause.__cause__
    return "unavailable"


def failed(store: str, operation: str, reason: str = "unavailable") -> None:
    global _revision
    key = (store, operation)
    previous = _outages.get(key)
    if previous is None or previous.reason != reason:
        log.warning("Connector %s (%s): %s", store, operation, reason)
    _revision += 1
    _outages[key] = Outage(reason, _revision)


def recovered(store: str, operation: str, *, authenticated: bool = False, before: int | None = None) -> None:
    removed = False
    # Een echte accountaanvraag bewijst dat de login weer werkt; openbare data en token-caches doen dat niet.
    for key, outage in list(_outages.items()):
        if key[0] == store and (key[1] == operation or (authenticated and outage.reason == "auth")):
            # Een trage, eerder begonnen succesaanvraag mag een nieuwere fout niet verbergen.
            if before is None or outage.revision <= before:
                del _outages[key]
                removed = True
    if removed:
        log.info("Connector %s (%s) hersteld", store, operation)


def unlinked(store: str, *, keep: tuple[str, ...] = ()) -> None:
    _epochs[store] = _epochs.get(store, 0) + 1
    for key in list(_outages):
        if key[0] == store and key[1] not in keep:
            del _outages[key]


def status() -> dict[str, list[dict[str, str | list[str]]]]:
    stores = sorted({store for store, _operation in _outages})
    return {
        "outages": [{"store": store, "reasons": sorted({outage.reason for key, outage in _outages.items() if key[0] == store})} for store in stores]
    }


def observe(
    store: str,
    operation: str,
    *,
    authenticated: bool = False,
    auth_errors: tuple[type[Exception], ...] = (),
) -> Callable[[Callable[P, Awaitable[T]]], Callable[P, Awaitable[T]]]:
    """Meld de uiteindelijke fout, niet een mislukte poging die een fallback of tokenvernieuwing oplost."""

    def decorate(call: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
        @wraps(call)
        async def observed(*args: P.args, **kwargs: P.kwargs) -> T:
            if store in _active.get():
                return await call(*args, **kwargs)
            token = _active.set(_active.get() | {store})
            before = _revision
            epoch = _epochs.get(store, 0)
            try:
                result = await call(*args, **kwargs)
            except (RuntimeError, httpx.HTTPError) as exc:
                cause: BaseException | None = exc
                skip = False
                while cause is not None:
                    skip = skip or isinstance(cause, NotLinked)
                    cause = cause.__cause__
                if not skip and (not authenticated or epoch == _epochs.get(store, 0)):
                    failed(store, operation, _reason(exc, authenticated, auth_errors))
                raise
            else:
                if not authenticated or epoch == _epochs.get(store, 0):
                    recovered(store, operation, authenticated=authenticated, before=before)
                return result
            finally:
                _active.reset(token)

        return observed

    return decorate
