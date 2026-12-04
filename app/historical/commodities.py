"""The six commodities this collector supports, with the spellings Agmarknet uses.

Kept separate from app.commodities on purpose: the dashboard's five-commodity list (and its MSP
tables, filters and tests) is not touched by historical collection.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class HistCommodity:
    name: str                      # canonical name stored in the CSVs
    api_names: tuple[str, ...]     # exact-match spellings to ask the API for, in order
    aliases: tuple[str, ...]       # spellings accepted in returned rows
    price_floor: Decimal           # Rs/quintal sanity range: catches Rs/kg and Rs/tonne unit errors
    price_ceiling: Decimal


COMMODITIES: tuple[HistCommodity, ...] = (
    HistCommodity("Wheat", ("Wheat",), ("wheat",), Decimal("1000"), Decimal("7000")),
    HistCommodity("Bajra", ("Bajra(Pearl Millet/Cumbu)", "Bajra"),
                  ("bajra", "bajra(pearl millet/cumbu)", "bajra(pearl millet)", "pearl millet"),
                  Decimal("800"), Decimal("6000")),
    HistCommodity("Maize", ("Maize",), ("maize",), Decimal("800"), Decimal("6000")),
    HistCommodity("Mustard", ("Mustard", "Rapeseed & Mustard"),
                  ("mustard", "rapeseed & mustard", "rapeseed and mustard", "rapeseed/mustard"),
                  Decimal("2500"), Decimal("12000")),
    HistCommodity("Soybean", ("Soyabean", "Soybean"),
                  ("soybean", "soyabean", "soya bean", "soyabeans", "soybeans"),
                  Decimal("2000"), Decimal("10000")),
    # Whole Bengal gram only; "Gram Dal", "Black Gram (Urd)" and "Green Gram (Moong)" are different
    # commodities and stay unsupported (rejected as unsupported_commodity).
    HistCommodity("Gram", ("Bengal Gram(Gram)(Whole)", "Gram", "Chana"),
                  ("gram", "chana", "gram (chana)", "bengal gram", "bengal gram(gram)(whole)", "chickpea"),
                  Decimal("2500"), Decimal("12000")),
)
BY_NAME = {c.name: c for c in COMMODITIES}


def _key(text) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


_INDEX = {_key(a): c.name for c in COMMODITIES for a in (c.name, *c.aliases, *c.api_names)}


def normalize(raw) -> str | None:
    """'BAJRA(Pearl Millet/Cumbu)' -> 'Bajra'; anything unsupported (e.g. 'Maize Seed') -> None."""
    return _INDEX.get(_key(raw))


def resolve(names) -> tuple[HistCommodity, ...]:
    """Turn user-supplied names into commodities, refusing unknown ones loudly."""
    out = []
    for n in names:
        canon = normalize(n)
        if canon is None:
            raise ValueError(f"unsupported commodity {n!r}; supported: {', '.join(BY_NAME)}")
        if BY_NAME[canon] not in out:
            out.append(BY_NAME[canon])
    return tuple(out)
