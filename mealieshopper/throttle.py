"""Begrenzers in het geheugen voor routes die zonder inlog werken: hoeveel per adres per periode.

Een begrenzer hoort bij een app (gemaakt in `register_routes`), niet bij de module: elke app begint leeg. Na een herstart
begint de telling opnieuw; wat langer moet gelden (mislukte inlogpogingen) staat in de database (auth_password.py).
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field

MAX_KEYS: int = 2000  # zoveel adressen onthoudt een begrenzer; daarna vergeet hij het adres dat het langst geleden begon


class Throttle:
    """Hooguit `limit` keer per `period` seconden voor elke sleutel (een vast venster vanaf de eerste keer)."""

    def __init__(self, limit: int, period: float) -> None:
        self.limit: int = limit
        self.period: float = period
        self._windows: OrderedDict[str, tuple[float, int]] = OrderedDict()

    def allow(self, key: str) -> bool:
        now: float = time.monotonic()
        started, count = self._windows.get(key, (now, 0))
        if now - started >= self.period:
            self._windows.pop(key, None)
            started, count = now, 0
        if count >= self.limit:
            return False
        self._windows[key] = (started, count + 1)
        while len(self._windows) > MAX_KEYS:
            self._windows.popitem(last=False)
        return True


@dataclass
class Skipped:
    """Wat een `RowBudget` in een periode wel telde maar niet liet opschrijven."""

    rows: int
    seconds: int


@dataclass
class RowBudget:
    """Hoeveel regels aanvragen zonder inlog in een periode mogen schrijven: per adres en in totaal. De rest telt alleen mee."""

    per_address: int
    total: int
    period: float
    _started: float = field(default_factory=time.monotonic)
    _written: int = 0
    _skipped: int = 0
    _counts: dict[str, int] = field(default_factory=dict)

    def admit(self, address: str) -> tuple[bool, bool, Skipped | None]:
        """(schrijf deze regel, dit is de eerste die niet geschreven wordt, wat de vorige periode oversloeg)."""
        now: float = time.monotonic()
        before: Skipped | None = None
        if now - self._started >= self.period:
            if self._skipped:
                before = Skipped(self._skipped, int(now - self._started))
            self._started, self._written, self._skipped = now, 0, 0
            self._counts.clear()
        if self._written < self.total and self._counts.get(address, 0) < self.per_address:
            self._written += 1
            self._counts[address] = self._counts.get(address, 0) + 1
            return True, False, before
        self._skipped += 1
        return False, self._skipped == 1, before
