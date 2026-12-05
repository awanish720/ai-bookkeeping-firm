"""Tests for tools/verify_rates.py with the Olostep API mocked: no network, no key."""
import json

import httpx
import pytest

from tools import verify_rates as vr

GOV = "https://comtax.wb.gov.in/GST/rates.html"          # an HTML page: markdown route
GOV_PDF = "https://comtax.wb.gov.in/GST/chart.pdf"      # a PDF: raw_pdf route

# Rows in the layout of the real consolidated chart (text extracted from the PDF).
CHART_TEXT = """
48. I 1006 Rice, pre-packaged and labelled 5% 22.09.2025-
67. Exempt 1006 Rice, other than pre-packaged and labelled Nil 22.09.2025-
116. I 1806 Chocolates and other food preparations containing cocoa 5% 22.09.2025-
67. II 3402 Organic surface-active agents (other than soap); washing preparations and cleaning
preparations, whether or not containing soap, other than those of heading 3401 18% 22.09.2025-
1. III 2202 10 All goods (including aerated waters), containing added sugar or other sweetening matter or flavoured 40% 22.09.2025-
"""
MARKDOWN_TABLE = "| 116 | I | 1806 | Chocolates and other food preparations containing cocoa | 5% | 22.09.2025- |"

TABLE = {"effective_from": "2025-09-22", "items": {
    "Ponni Rice": {"slab": 5, "hsn": "1006"},
    "Chocolate Bar 40g": {"slab": 18, "hsn": "1806"},          # wrong on purpose: the chart says 5
    "Detergent Powder 1kg": {"slab": 18, "hsn": "3402"},
    "Cola Soft Drink 750ml": {"slab": 40, "hsn": "2202"},
    "Mystery Item": {"slab": 5, "hsn": "9999"}}}


def mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def ok_response(text=CHART_TEXT):
    return httpx.Response(200, json={"id": "scrape_123", "object": "scrape", "result": {"markdown_content": text}})


def test_parse_pdf_style_text_and_markdown_tables():
    rows = vr.parse_chart(CHART_TEXT)
    assert len(rows) == 5 and {r["rate"] for r in rows} == {0, 5, 18, 40}
    assert vr.parse_chart(MARKDOWN_TABLE)[0]["rate"] == 5


def test_verify_finds_ok_mismatch_and_not_found():
    report = vr.verify(TABLE, CHART_TEXT)
    by = {r["item"]: r for r in report["results"]}
    assert by["Ponni Rice"]["status"] == "ok" and by["Ponni Rice"]["chart_rates_for_heading"] == [0, 5]
    assert by["Chocolate Bar 40g"]["status"] == "mismatch" and by["Chocolate Bar 40g"]["chart_rates_for_heading"] == [5]
    assert by["Detergent Powder 1kg"]["status"] == "ok" and by["Cola Soft Drink 750ml"]["status"] == "ok"
    assert by["Mystery Item"]["status"] == "not_found"
    assert [m["item"] for m in report["mismatches"]] == ["Chocolate Bar 40g"]


def test_fetch_sends_the_right_request_and_reads_markdown_content():
    seen = {}
    def handler(request):
        seen["auth"], seen["body"] = request.headers["authorization"], json.loads(request.content)
        return ok_response()
    text, scrape_id, pdf_hash = vr.fetch_page(GOV, api_key="k123", client=mock_client(handler))
    assert "Chocolates" in text and scrape_id == "scrape_123" and pdf_hash == ""
    assert seen["auth"] == "Bearer k123"
    assert seen["body"] == {"url_to_scrape": GOV, "formats": ["markdown"], "country": "IN"}


def test_only_official_government_pages_are_allowed():
    for bad in ("https://example.com/gst-rates", "http://comtax.wb.gov.in/chart", "https://evilgov.in.example.com/x"):
        with pytest.raises(vr.OlostepError, match="official"):
            vr.fetch_page(bad, api_key="k", client=mock_client(lambda r: ok_response()))


def test_missing_key_bad_key_empty_page_and_no_internet_give_friendly_errors(monkeypatch):
    monkeypatch.delenv("OLOSTEP_API_KEY", raising=False)
    with pytest.raises(vr.OlostepError, match="OLOSTEP_API_KEY"):
        vr.fetch_page(GOV, client=mock_client(lambda r: ok_response()))
    with pytest.raises(vr.OlostepError, match="rejected"):
        vr.fetch_page(GOV, "k", mock_client(lambda r: httpx.Response(402, json={})))
    with pytest.raises(vr.OlostepError, match="no text"):
        vr.fetch_page(GOV, "k", mock_client(lambda r: ok_response("")))
    def offline(request):
        raise httpx.ConnectError("no route")
    with pytest.raises(vr.OlostepError, match="internet"):
        vr.fetch_page(GOV, "k", mock_client(offline))


def test_a_gateway_timeout_is_retried_once():
    calls = []
    def handler(request):
        calls.append(1)
        return httpx.Response(504, json={}) if len(calls) == 1 else ok_response()
    text, _, _ = vr.fetch_page(GOV, "k", mock_client(handler))
    assert len(calls) == 2 and text


def test_run_writes_the_source_report(tmp_path):
    table_file = tmp_path / "gst_rates.json"
    table_file.write_text(json.dumps(TABLE))
    out = tmp_path / "rate_sources.json"
    record = vr.run(GOV, out, table_file, client=mock_client(lambda r: ok_response()), api_key="k")
    saved = json.loads(out.read_text())
    assert "state tax department compilation" in saved["source_description"]
    assert saved["source_url"] == GOV and saved["fetched_at"] and saved["olostep_scrape_id"] == "scrape_123"
    assert saved["items_checked"] == 5 and saved["items_ok"] == 3
    assert [m["item"] for m in saved["mismatches"]] == ["Chocolate Bar 40g"] and saved["not_found"] == ["Mystery Item"]
    assert record == saved


def test_a_page_with_no_rate_rows_is_reported_not_trusted(tmp_path):
    table_file = tmp_path / "t.json"
    table_file.write_text(json.dumps(TABLE))
    with pytest.raises(vr.OlostepError, match="no rate rows"):
        vr.run(GOV, tmp_path / "o.json", table_file, client=mock_client(lambda r: ok_response("hello world")), api_key="k")


def test_a_slow_olostep_is_reported_as_a_timeout_not_as_no_internet():
    def slow(request):
        raise httpx.ReadTimeout("too slow")
    with pytest.raises(vr.OlostepError, match="did not answer"):
        vr.fetch_page(GOV, "k", mock_client(slow))


def test_two_olostep_timeouts_in_a_row_give_a_clear_message():
    with pytest.raises(vr.OlostepError, match="timed out while scraping"):
        vr.fetch_page(GOV, "k", mock_client(lambda r: httpx.Response(504, json={})))



# ---- PDF route: Olostep fetches the file, we decode its stored copy and read the text locally

import base64

FAKE_PDF = b"%PDF-1.4 a pretend pdf"
HOSTED = "https://olostep-storage.example/copy.txt"


def pdf_client(stored: bytes, seen: dict = None):
    def handler(request):
        if request.url.host == "api.olostep.com":
            if seen is not None:
                seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"id": "scrape_pdf", "result": {"markdown_hosted_url": HOSTED}})
        return httpx.Response(200, content=stored)            # the stored copy
    return mock_client(handler)


def test_pdf_route_asks_for_the_raw_file_decodes_the_stored_copy_and_reads_it_locally(monkeypatch):
    got = {}
    monkeypatch.setattr(vr, "_pdf_text", lambda pdf: got.setdefault("pdf", pdf) and CHART_TEXT)
    seen = {}
    text, scrape_id, pdf_hash = vr.fetch_page(GOV_PDF, "k", pdf_client(base64.b64encode(FAKE_PDF), seen))
    assert seen["body"] == {"url_to_scrape": GOV_PDF, "formats": ["raw_pdf"], "country": "IN"}
    assert got["pdf"] == FAKE_PDF                              # base64 decoded back to the exact bytes
    assert text == CHART_TEXT and scrape_id == "scrape_pdf" and len(pdf_hash) == 64


def test_pdf_route_also_accepts_a_plain_stored_pdf(monkeypatch):
    monkeypatch.setattr(vr, "_pdf_text", lambda pdf: CHART_TEXT if pdf == FAKE_PDF else "")
    assert vr.fetch_page(GOV_PDF, "k", pdf_client(FAKE_PDF))[0] == CHART_TEXT


def test_a_stored_copy_that_is_not_a_pdf_is_refused():
    with pytest.raises(vr.OlostepError, match="not a PDF"):
        vr.fetch_page(GOV_PDF, "k", pdf_client(b"<html>sorry</html>"))



# ---- monitoring: what the weekly job alerts on

def test_monitor_is_quiet_when_nothing_changed():
    rec = {"mismatches": [], "not_found": [], "source_pdf_sha256": "abc", "fetched_at": "2026-12-12T03:30:00"}
    assert vr.problems_since({"source_pdf_sha256": "abc"}, rec) == []
    assert vr.problems_since(None, rec) == []                     # first ever run


def test_monitor_alerts_on_a_changed_chart_a_mismatch_and_a_missing_heading():
    rec = {"mismatches": [{"item": "Sugar", "hsn": "1701", "our_slab": 5, "chart_rates_for_heading": [18]}],
           "not_found": ["Tea Powder 250g"], "source_pdf_sha256": "new"}
    found = vr.problems_since({"source_pdf_sha256": "old", "fetched_at": "2026-12-05T10:38:20"}, rec)
    assert len(found) == 3
    assert any("changed since the check on 2026-12-05" in f for f in found)
    assert any(f.startswith("Sugar") for f in found) and any(f.startswith("Tea Powder") for f in found)
