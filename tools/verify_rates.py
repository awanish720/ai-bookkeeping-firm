"""Check our local GST rate table against an official government rate page, fetched with Olostep.

    python -m tools.verify_rates [--url https://...gov.in/...]

Olostep (https://www.olostep.com) is a web-scraping API: we send it the URL of a public
government rate chart and it returns the page text. We then check every item in
data/gst_rates.json: its slab must appear among the rates the chart lists for the item's HSN
heading. The result (source URL, fetch date, mismatches) is saved to data/rate_sources.json.

Scope, on purpose: only official government rate pages (*.gov.in / *.nic.in). Nothing about
any business, person or GSTIN is ever sent to Olostep. The check cannot read the chart's
conditions (e.g. 'pre-packaged and labelled'), so a human still reviews the report."""
import argparse
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

OLOSTEP_URL = "https://api.olostep.com/v1/scrapes"
# Official state tax department compilation of GST rates (West Bengal Commercial Taxes Directorate): the
# consolidated chart of goods w.e.f. 22.09.2025, compiled from the CBIC rate notifications. Marked "for reference only".
SOURCE_DESCRIPTION = ("official state tax department compilation of GST rates (West Bengal Commercial Taxes "
                      "Directorate), compiled from CBIC Notification 9/2025-Central Tax (Rate); not a CBIC page")
DEFAULT_SOURCE = "https://comtax.wb.gov.in/GST/GST_PPU/CONSOLIDATED%20GST%20RATE%20CHART%20OF%20GOODS_20260416.pdf"
OFFICIAL_SUFFIXES = (".gov.in", ".nic.in")


class OlostepError(Exception):
    """A problem fetching the page. The message is safe to show a user."""


def check_official(url: str) -> None:
    host = (urlparse(url).hostname or "").lower()
    if urlparse(url).scheme != "https" or not host.endswith(OFFICIAL_SUFFIXES):
        raise OlostepError(f"Refusing {url}: only official https government rate pages (*.gov.in, *.nic.in) are allowed.")


def fetch_page(url: str, api_key: Optional[str] = None, client: Optional[httpx.Client] = None) -> tuple:
    """Fetch a page as text through Olostep. Returns (text, scrape_id)."""
    check_official(url)
    api_key = api_key or os.getenv("OLOSTEP_API_KEY")
    if not api_key:
        raise OlostepError("OLOSTEP_API_KEY is missing. Add it to .env (see .env.example).")
    own_client = client is None
    client = client or httpx.Client(timeout=90)
    try:
        for attempt in (1, 2):                      # a 504 means 'did not finish in time; safe to retry'
            try:
                resp = client.post(OLOSTEP_URL, headers={"Authorization": f"Bearer {api_key}"},
                                   json={"url_to_scrape": url, "formats": ["markdown"]})
            except httpx.TransportError:
                raise OlostepError("Can't reach Olostep. Check the internet connection and try again.")
            if resp.status_code != 504 or attempt == 2:
                break
    finally:
        if own_client:
            client.close()
    if resp.status_code == 402:
        raise OlostepError("Olostep rejected the API key (invalid or out of credits).")
    if resp.status_code != 200:
        raise OlostepError(f"Olostep returned an error ({resp.status_code}).")
    data = resp.json()
    text = ((data.get("result") or {}).get("markdown_content") or "").strip()
    if not text:
        raise OlostepError("Olostep returned no text for this page. If it is a PDF, text extraction may not be "
                           "supported; try --url with an HTML rate page.")
    return text, data.get("id", "")


# ------------------------------------------------------------------ parsing ----

# One chart row:  <serial> <schedule> <HSN/heading and description> <rate> <validity date>
ROW = re.compile(r"(?<!\d)(\d{1,4}[A-Z]?)\.?\s+(Exempt|III|IV|VI|II|I|V)\s+(.+?)\s+(Nil|\d+(?:\.\d+)?\s?%)\s+(\d{2}\.\d{2}\.\d{4})")


def parse_chart(text: str) -> list:
    """Pull rows out of the page text. Works on PDF-style text and on markdown tables
    (pipes and line breaks are flattened first). Returns [{'heading_text', 'rate'}]."""
    flat = re.sub(r"[|\n\r\f]+", " ", text)
    flat = re.sub(r"\s+", " ", flat)
    rows = []
    for m in ROW.finditer(flat):
        rate = 0 if m.group(4) == "Nil" else int(float(m.group(4).replace("%", "").strip()))
        rows.append({"heading_text": m.group(3), "rate": rate})
    return rows


def rates_for_heading(rows: list, hsn: str) -> tuple:
    """Rates the chart lists for a 4-digit heading, and the matching row texts."""
    hits = [r for r in rows if re.search(r"(?<!\d)" + re.escape(hsn), r["heading_text"][:50])]
    return sorted({r["rate"] for r in hits}), [r["heading_text"][:110] for r in hits[:3]]


def verify(table: dict, text: str) -> dict:
    """Compare every item in the rate table with the chart text."""
    rows = parse_chart(text)
    results = []
    for name, info in table["items"].items():
        chart_rates, snippets = rates_for_heading(rows, info["hsn"])
        status = "not_found" if not chart_rates else "ok" if info["slab"] in chart_rates else "mismatch"
        results.append({"item": name, "hsn": info["hsn"], "our_slab": info["slab"],
                        "chart_rates_for_heading": chart_rates, "status": status, "chart_rows": snippets})
    return {"rows_parsed": len(rows), "results": results,
            "mismatches": [r for r in results if r["status"] == "mismatch"],
            "not_found": [r["item"] for r in results if r["status"] == "not_found"]}


def run(url: str = DEFAULT_SOURCE, out: Path = ROOT / "data" / "rate_sources.json",
        table_path: Path = ROOT / "data" / "gst_rates.json", client: Optional[httpx.Client] = None,
        api_key: Optional[str] = None) -> dict:
    table = json.loads(table_path.read_text())
    text, scrape_id = fetch_page(url, api_key=api_key, client=client)
    report = verify(table, text)
    if report["rows_parsed"] == 0:
        raise OlostepError("Fetched the page but found no rate rows in it; the format is not one this checker reads.")
    record = {"source_url": url, "source_description": SOURCE_DESCRIPTION, "fetched_at": datetime.now().isoformat(timespec="seconds"),
              "fetched_via": "Olostep /v1/scrapes (markdown)", "olostep_scrape_id": scrape_id,
              "table_effective_from": table["effective_from"], "items_checked": len(report["results"]),
              "items_ok": sum(r["status"] == "ok" for r in report["results"]),
              "mismatches": report["mismatches"], "not_found": report["not_found"],
              "rows_parsed": report["rows_parsed"], "results": report["results"],
              "note": "An item is 'ok' when our slab appears among the rates the chart lists for its HSN heading. "
                      "Conditions such as 'pre-packaged and labelled' are not checked: a human reads the rows."}
    out.write_text(json.dumps(record, indent=2) + "\n")
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify data/gst_rates.json against an official rate page via Olostep.")
    parser.add_argument("--url", default=DEFAULT_SOURCE)
    args = parser.parse_args()
    try:
        record = run(args.url)
    except OlostepError as e:
        raise SystemExit(f"Could not verify: {e}")
    print(f"Source: {record['source_url']}\nFetched: {record['fetched_at']} via Olostep ({record['rows_parsed']} rows parsed)")
    print(f"{record['items_ok']}/{record['items_checked']} items match the chart; "
          f"{len(record['mismatches'])} mismatches; {len(record['not_found'])} not found")
    for m in record["mismatches"]:
        print(f"  MISMATCH {m['item']} (HSN {m['hsn']}): our {m['our_slab']}% vs chart {m['chart_rates_for_heading']}")
    for name in record["not_found"]:
        print(f"  NOT FOUND {name}")
    print("Saved data/rate_sources.json")


if __name__ == "__main__":
    main()
