"""Backend-neutral request and result types."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from graylog_mcp.timerange import TimeRange

# field types Graylog reports for a mapping that percentiles, averages and range queries accept
NUMERIC_TYPES = frozenset({"long", "int", "integer", "double", "float", "short", "byte", "scaled_float", "numeric"})


def is_number_type(kind: str | None) -> bool:
    """Whether a reported field type holds numbers; None (not reported) counts as one. A field mapped differently
    across indices can be reported as ``compound(long,double)``: a number only when every mapping is one."""
    if kind is None:
        return True
    if kind.startswith("compound(") and kind.endswith(")"):
        return all(part.strip() in NUMERIC_TYPES for part in kind[len("compound(") : -1].split(","))
    return kind in NUMERIC_TYPES


@dataclass(frozen=True)
class MessageQuery:
    query: str
    timerange: TimeRange
    streams: tuple[str, ...] = ()
    fields: tuple[str, ...] | None = None  # None: all fields
    sort_field: str = "timestamp"
    sort_order: str = "desc"  # "asc" | "desc"
    limit: int = 50
    offset: int = 0


@dataclass
class RawMessage:
    fields: dict[str, Any]
    index: str | None = None
    id: str | None = None


@dataclass
class MessagePage:
    messages: list[RawMessage]
    total: int | None  # None when the API does not report it (Scripting API)
    api: str = ""


@dataclass(frozen=True)
class Metric:
    function: str  # count | min | max | avg | sum | card | percentile
    field: str | None = None
    percentile: float | None = None  # 0 to 100, for "percentile"
    sort: str | None = None  # "asc" | "desc": order the groups by this metric instead of by count

    @property
    def name(self) -> str:
        if self.function == "percentile":
            return f"percentile({self.field},{self.percentile:g})"
        return f"{self.function}({self.field or ''})"


COUNT = Metric("count")


@dataclass
class AggRow:
    keys: list[Any]
    values: dict[str, Any] = field(default_factory=dict)


# Bucket Graylog returns for documents without the grouped field (5.x+ pivots).
MISSING_MARKERS = frozenset({"(Empty Value)"})


def normalize_key(value: Any) -> Any:
    return None if value in MISSING_MARKERS else value


def normalize_value(value: Any) -> Any:
    """A metric over no values: Graylog answers "NaN" (percentile, avg) or "-Infinity" / "Infinity" (max, min)."""
    if isinstance(value, str) and value in ("NaN", "Infinity", "-Infinity"):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


@dataclass
class AggResult:
    rows: list[AggRow]
    total: int | None = None  # all matching documents, grouped or not
    api: str = ""
    sampled: int | None = None  # counted over this many messages instead of the whole range
    dropped: tuple[str, ...] = ()  # fields mapped as text whose metrics were left out: their values are absent

    @property
    def note(self) -> str | None:
        """Why figures over ``dropped`` fields are missing, for the reader of a result that has none."""
        if not self.dropped:
            return None
        names = ", ".join(repr(f) for f in self.dropped)
        return f"{names} is stored as text in some indices, so Graylog cannot compute percentiles, sums or averages"

    def split_missing(self, metric: str = "count()") -> tuple[list[AggRow], int]:
        """Rows sorted by count, without the bucket of documents lacking the field; plus that bucket's count."""
        present, missing = [], 0
        for row in self.rows:
            if not row.keys or any(k is None for k in row.keys):
                missing += int(row.values.get(metric) or 0)
            else:
                present.append(row)
        present.sort(key=lambda r: -(r.values.get(metric) or 0))
        return present, missing


def stream_query(query: str, streams: tuple[str, ...]) -> str:
    """Restrict a Lucene query to streams (used where the API takes a single filter)."""
    if not streams:
        return query
    clause = " OR ".join(f"streams:{s}" for s in streams)
    base = query.strip() or "*"
    return f"({base}) AND ({clause})" if base != "*" else f"({clause})"
