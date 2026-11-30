"""Which sources exist and in what order they are tried."""
from __future__ import annotations

from ..config import settings
from .base import PRIMARY, VERIFICATION, Source
from .datagov import DataGovSource, build_variety_source
from .enam import EnamSource
from .legacy import LegacySource


def build_sources(client=None) -> list[Source]:
    """Price sources + verification sources, ordered by priority (lowest number first).

    Passing `client` (tests / scripts) means "use exactly this one legacy-style client".
    """
    if client is not None:
        return [LegacySource(client=client, name="legacy", enabled=True)]
    http_sources: list[Source] = [
        DataGovSource(),
        build_variety_source(),
        LegacySource(),
        EnamSource(),
    ]
    return sorted(http_sources, key=lambda s: s.priority)


def price_sources(sources: list[Source]) -> list[Source]:
    return [s for s in sources if s.role != VERIFICATION]


def verification_sources(sources: list[Source]) -> list[Source]:
    return [s for s in sources if s.role == VERIFICATION]


PRIMARY_NAME = "datagov"
__all__ = ["build_sources", "price_sources", "verification_sources", "PRIMARY"]
