"""Demo mode helpers (used by the Hugging Face Space).

On startup the ledger is rebuilt from the 60 bundled synthetic bills and the committed readings in
data/cache, in cache-only mode: the AI is never called, so the demo costs nothing and cannot spend
anyone's quota. Every visitor gets a private copy of that ledger, so one visitor's approvals never show
up for another. A restart resets everything."""
import os
import shutil
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from agent import run as agent_run

ROOT = Path(__file__).resolve().parent.parent
DEMO_BILLS = ROOT / "demo" / "bills"
DEMO_MONTH = "2026-11"
EXPECTED_BILLS = 60

# Bills a visitor can send through the live "check a bill" reader (label -> bill id).
SAMPLES = {"B004": "a clean purchase", "B012": "a clean purchase from another state (IGST)",
           "B014": "planted error: wrong total", "B003": "planted error: invalid supplier GSTIN",
           "B011": "planted error: old 12% rate", "B022": "planted defect: rotated image"}


# Demo mode writes ONLY under the system temp folder, never inside the project (a shared host may make it read-only).
DEMO_TEMP = Path(os.getenv("DEMO_SEED_DIR") or tempfile.gettempdir()) / "bookkeeping-demo"
SEED_PATH = DEMO_TEMP / "seed.db"
DEMO_TRACE_DIR = DEMO_TEMP / "traces"
DEMO_DRAFTS_DIR = DEMO_TEMP / "drafts"


class DemoBuildError(Exception):
    pass


def build_seed(db_path: Path) -> dict:
    """Run the real pipeline on the bundled bills, reading ONLY from the cache. Fails loudly if any
    bill would need the AI (a changed image or prompt), rather than quietly calling it."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)
    summary = agent_run.run(DEMO_MONTH, DEMO_BILLS, workers=2, db_path=db_path, use_second_look=True,
                            use_second_opinion=False, cache_only=True, trace_dir=DEMO_TRACE_DIR)
    counts = summary["counts"]
    if summary["not_processed"] or counts["failed"] or counts["posted"] + counts["flagged"] != EXPECTED_BILLS:
        raise DemoBuildError(f"The demo ledger did not build cleanly from the cache: {counts}. "
                             "The bundled images and data/cache have probably drifted apart.")
    return counts


def ensure_seed(path: Path = None) -> Path:
    """The seed ledger: built once at container start (python -m app.demo), or on first use if missing.
    Built next to its final name and renamed, so a visitor can never see a half-written file."""
    path = path or SEED_PATH
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        building = path.with_suffix(".building")
        build_seed(building)
        building.replace(path)
    return path


def new_session_ledger(seed: Path) -> Path:
    """A private copy of the seed ledger for one visitor."""
    folder = Path(tempfile.mkdtemp(prefix="demo-session-"))
    target = folder / "ledger.db"
    shutil.copy(seed, target)
    return target


def reset_session_ledger(session_ledger: Path, seed: Path) -> None:
    shutil.copy(seed, session_ledger)


class UsageLimiter:
    """At most `max_events` AI calls per `window_s` seconds across ALL visitors of this process. Per-session
    limits are easy to dodge by opening a new session; this one protects the shared API key."""
    def __init__(self, max_events: int, window_s: float = 3600, clock: Callable[[], float] = time.time):
        self.max_events, self.window_s, self.clock = max_events, window_s, clock
        self._events: deque = deque()
        self._lock = threading.Lock()

    def _trim(self) -> None:
        cutoff = self.clock() - self.window_s
        while self._events and self._events[0] <= cutoff:
            self._events.popleft()

    def allow(self) -> bool:
        with self._lock:
            self._trim()
            if len(self._events) >= self.max_events:
                return False
            self._events.append(self.clock())
            return True

    def remaining(self) -> int:
        with self._lock:
            self._trim()
            return self.max_events - len(self._events)


if __name__ == "__main__":      # run at container start: build the seed now, and stop loudly if it cannot be built
    try:
        building = SEED_PATH.with_suffix(".building")
        counts = build_seed(building)
        building.replace(SEED_PATH)
    except DemoBuildError as e:
        sys.exit(f"DEMO BUILD FAILED: {e}")
    print(f"Demo ledger ready at {SEED_PATH}: {counts}")
