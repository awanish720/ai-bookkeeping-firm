"""Demo mode: the Space must rebuild offline from the bundled bills, isolate visitors, and cap AI use."""
import hashlib
import json
import os
import subprocess
import sys

import pytest
from streamlit.testing.v1 import AppTest

from agent import llm
from app import demo
from tests.test_validate import ROOT
from tools.extract import CACHE_DIR, PROMPT_VERSION
from tools.ledger import Ledger

APP = str(ROOT / "app" / "streamlit_app.py")
MONTH = demo.DEMO_MONTH


def test_every_bundled_bill_matches_its_cached_reading():
    """If an image or the prompt drifts from the cache, the demo would need the AI. Catch that here."""
    images = sorted(demo.DEMO_BILLS.glob("B*.png"))
    assert len(images) == demo.EXPECTED_BILLS
    for img in images:
        saved = json.loads((CACHE_DIR / f"{img.stem}.json").read_text())
        assert hashlib.sha256(img.read_bytes()).hexdigest() == saved["image_sha256"], img.name
        assert saved["prompt_version"] == PROMPT_VERSION, img.name


def test_the_demo_ledger_builds_from_the_cache_without_ever_calling_the_ai(tmp_path, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("the demo build called the AI")
    monkeypatch.setattr(llm, "generate", forbidden)
    counts = demo.build_seed(tmp_path / "seed.db")
    assert counts["failed"] == 0 and counts["posted"] + counts["flagged"] == demo.EXPECTED_BILLS
    assert counts["posted"] > 0 and counts["flagged"] > 0


def test_the_build_fails_loudly_instead_of_calling_the_ai_when_the_cache_is_missing(tmp_path, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("a cache miss fell through to the AI")
    monkeypatch.setattr(llm, "generate", forbidden)
    empty = tmp_path / "empty-cache"
    empty.mkdir()
    from tools import extract
    # point the default cache folder at an empty one: every bill is now a cache miss
    monkeypatch.setattr(extract.extract_bill_cached, "__defaults__", (empty, False, False, False))
    with pytest.raises(demo.DemoBuildError):
        demo.build_seed(tmp_path / "seed.db")


@pytest.fixture(scope="module")
def seed(tmp_path_factory):
    path = tmp_path_factory.mktemp("seed") / "seed.db"
    demo.build_seed(path)
    return path


def test_ensure_seed_builds_once_then_reuses_it(tmp_path, monkeypatch):
    target = tmp_path / "sub" / "seed.db"
    assert not target.exists()
    assert demo.ensure_seed(target) == target and target.exists()
    assert not target.with_suffix(".building").exists()            # the temporary name is gone
    stamp = target.stat().st_mtime_ns
    demo.ensure_seed(target)                                       # second call: reused, not rebuilt
    assert target.stat().st_mtime_ns == stamp


def test_visitors_have_private_ledgers(seed):
    a, b = demo.new_session_ledger(seed), demo.new_session_ledger(seed)
    assert a != b
    la, lb = Ledger(a), Ledger(b)
    item = la.review_items(MONTH)[0]
    la.reject_review(item["id"])
    assert len(la.review_items(MONTH)) == len(lb.review_items(MONTH)) - 1       # B was not touched
    demo.reset_session_ledger(a, seed)
    la.close()
    la = Ledger(a)
    assert len(la.review_items(MONTH)) == len(lb.review_items(MONTH))
    la.close(), lb.close()


def test_the_limiter_allows_n_calls_then_blocks_until_the_window_passes():
    now = [1000.0]
    limiter = demo.UsageLimiter(3, window_s=60, clock=lambda: now[0])
    assert [limiter.allow() for _ in range(4)] == [True, True, True, False]
    assert limiter.remaining() == 0
    now[0] += 61
    assert limiter.allow() and limiter.remaining() == 2


def test_the_app_in_demo_mode_shows_the_banner_and_keeps_each_visitor_separate(monkeypatch, tmp_path):
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setattr(demo, "SEED_PATH", tmp_path / "seed" / "seed.db")
    monkeypatch.setenv("LEDGER_DB", str(tmp_path / "must-not-be-used.db"))     # demo mode ignores it
    one = AppTest.from_file(APP, default_timeout=120).run()
    assert not one.exception
    assert any(i.value == "Demo with synthetic bills. Resets on restart." for i in one.info)
    assert any(b.label == "Reset my demo" for b in one.sidebar.button)
    assert not any(b.label == "Run the agent on this month" for b in one.sidebar.button)
    pending = lambda at: next(m.value for m in at.sidebar.metric if m.label == "In review queue")
    before = pending(one)
    next(b for b in one.button if b.key and b.key.startswith("reject_")).click()
    one.run()
    assert pending(one) == str(int(before) - 1)
    two = AppTest.from_file(APP, default_timeout=120).run()                      # a different visitor
    assert pending(two) == before
    assert not (tmp_path / "must-not-be-used.db").exists()


def test_the_container_start_command_builds_the_seed(tmp_path):
    """Runs the real command the Space container runs first: python -m app.demo."""
    env = {**os.environ, "DEMO_SEED_DIR": str(tmp_path / "does" / "not" / "exist" / "yet")}
    done = subprocess.run([sys.executable, "-m", "app.demo"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-500:]
    assert "Demo ledger ready" in done.stdout
    assert (tmp_path / "does" / "not" / "exist" / "yet" / "bookkeeping-demo" / "seed.db").exists()


def test_demo_mode_writes_nothing_inside_the_project(tmp_path, monkeypatch):
    """On a shared host the project folder may be read-only: the demo must only write to temp folders."""
    monkeypatch.setattr(demo, "DEMO_TRACE_DIR", tmp_path / "trace-out")
    project_trace = ROOT / "traces" / f"{MONTH}.jsonl"
    before = project_trace.stat().st_mtime_ns if project_trace.exists() else None
    demo.build_seed(tmp_path / "seed.db")
    after = project_trace.stat().st_mtime_ns if project_trace.exists() else None
    assert before == after                                         # the project's trace file was not touched
    assert (tmp_path / "trace-out" / f"{MONTH}.jsonl").exists()    # it went to the temp folder instead
