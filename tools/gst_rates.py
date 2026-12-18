"""Current GST slabs, read from a local table (data/gst_rates.json).

A local file instead of a live fetch: the demo has to work offline and the slabs
only change when the GST Council meets. The table is the single source of truth
for the validator."""
import json
from datetime import date
from functools import lru_cache
from pathlib import Path

RATES_FILE = Path(__file__).resolve().parent.parent / "data" / "gst_rates.json"
SOURCES_FILE = RATES_FILE.parent / "rate_sources.json"     # written by tools/verify_rates.py (Olostep)
STALE_DAYS = 30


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


def _find_item(item_name: str):
    wanted = " ".join(item_name.lower().split())
    for name, info in load_rates().get("items", {}).items():
        if " ".join(name.lower().split()) == wanted:
            return info
    return None


def lookup_slab(item_name: str):
    """Correct current slab for a known item (matched ignoring case and extra spaces), else None."""
    info = _find_item(item_name)
    return info["slab"] if info else None


def verification(sources_file: Path = None, today: date = None) -> dict:
    """How (and when) the rate table was last checked against the official chart through Olostep.
    No day-by-day counters, so API responses stay stable; 'stale' flips only after STALE_DAYS."""
    f = sources_file or SOURCES_FILE
    if not f.exists():
        return {"verified": False, "status": "never verified against an official source",
                "warning": "Run python -m tools.verify_rates before relying on these slabs."}
    rec = json.loads(f.read_text(encoding="utf-8"))
    checked_on = date.fromisoformat(rec["fetched_at"][:10])
    stale = ((today or date.today()) - checked_on).days > STALE_DAYS
    clean = not rec.get("mismatches") and not rec.get("not_found")
    out = {"verified": True, "verified_on": checked_on.isoformat(), "via": "Olostep",
           "source": rec.get("source_description", ""), "source_url": rec.get("source_url", ""),
           "items_ok": rec.get("items_ok"), "items_checked": rec.get("items_checked"),
           "all_match": clean, "stale": stale,
           "status": f"{rec.get('items_ok')}/{rec.get('items_checked')} slabs match the official chart"}
    unchecked = len(load_rates().get("items", {})) - (rec.get("items_checked") or 0)
    if unchecked > 0:
        out["items_not_yet_checked_via_olostep"] = unchecked
    if not clean:
        out["warning"] = "Some slabs did not match the official chart: see data/rate_sources.json."
    elif stale:
        out["warning"] = f"Last checked more than {STALE_DAYS} days ago: run python -m tools.verify_rates."
    elif unchecked > 0:
        out["warning"] = (f"{unchecked} items in the table were added after the last Olostep check (they were checked "
                          f"against the same chart read directly): run python -m tools.verify_rates.")
    return out
