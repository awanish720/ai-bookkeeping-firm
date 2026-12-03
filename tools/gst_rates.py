"""Current GST slabs, read from a local table (data/gst_rates.json).

A local file instead of a live fetch: the demo has to work offline and the slabs
only change when the GST Council meets. The table is the single source of truth
for the validator."""
import json
from datetime import date
from functools import lru_cache
from pathlib import Path

RATES_FILE = Path(__file__).resolve().parent.parent / "data" / "gst_rates.json"


@lru_cache(maxsize=1)
def load_rates() -> dict:
    return json.loads(RATES_FILE.read_text(encoding="utf-8"))


def effective_from() -> date:
    return date.fromisoformat(load_rates()["effective_from"])


def is_current_slab(percent: int) -> bool:
    return percent in load_rates()["current_slabs"]


def is_retired_slab(percent: int, on: date) -> bool:
    """True if `percent` was abolished and the bill is dated on/after the change."""
    return percent in load_rates()["retired_slabs"] and on >= effective_from()
