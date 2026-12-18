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
import base64
import hashlib
import io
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
# Route the fetch through India. Measured on 2026-12-05: from Olostep's default region the chart timed out after
# ~111 s three times in a row; with country "IN" it answered in 34-42 s. Indian government sites are often slow or
# unreachable from abroad.
COUNTRY = "IN"


class OlostepError(Exception):
    """A problem fetching the page. The message is safe to show a user."""


def check_official(url: str) -> None:
    host = (urlparse(url).hostname or "").lower()
    if urlparse(url).scheme != "https" or not host.endswith(OFFICIAL_SUFFIXES):
        raise OlostepError(f"Refusing {url}: only official https government rate pages (*.gov.in, *.nic.in) are allowed.")


def fetch_page(url: str, api_key: Optional[str] = None, client: Optional[httpx.Client] = None) -> tuple:
    """Fetch an official page as text through Olostep. Returns (text, scrape_id, pdf_sha256 or "").

    HTML pages come back as markdown. For a PDF, Olostep does not extract the text (it returns the file's raw
    bytes), so we ask for the original file (format raw_pdf), download Olostep's stored copy, and extract the
    text locally with pypdf."""
    check_official(url)
    api_key = api_key or os.getenv("OLOSTEP_API_KEY")
    if not api_key or api_key.startswith("paste-your"):          # empty, or still the .env.example placeholder
        raise OlostepError("OLOSTEP_API_KEY is missing. Add it to .env (see .env.example).")
    is_pdf = urlparse(url).path.lower().endswith(".pdf")
    body = {"url_to_scrape": url, "formats": ["raw_pdf"] if is_pdf else ["markdown"], "country": COUNTRY}
    own_client = client is None
    # Olostep can take about two minutes on a slow site before answering (or timing out itself), so wait 3 minutes.
    client = client or httpx.Client(timeout=180)
    try:
        for attempt in (1, 2):                      # a 504 means 'did not finish in time; safe to retry'
            try:
                resp = client.post(OLOSTEP_URL, headers={"Authorization": f"Bearer {api_key}"}, json=body)
            except httpx.TimeoutException:
                raise OlostepError("Olostep did not answer within 3 minutes. Try again later, or try another page.")
            except httpx.TransportError:
                raise OlostepError("Can't reach Olostep. Check the internet connection and try again.")
            if resp.status_code != 504 or attempt == 2:
                break
        if resp.status_code == 504:
            raise OlostepError("Olostep timed out while scraping the page (twice). Try again later, or another page.")
        if resp.status_code == 402:
            raise OlostepError("Olostep rejected the API key (invalid or out of credits).")
        if resp.status_code != 200:
            raise OlostepError(f"Olostep returned an error ({resp.status_code}).")
        data = resp.json()
        result = data.get("result") or {}
        if is_pdf:
            pdf = _download_stored_pdf(result, client)
            return _pdf_text(pdf), data.get("id", ""), hashlib.sha256(pdf).hexdigest()
        text = (result.get("markdown_content") or "").strip()
        if not text:
            raise OlostepError("Olostep returned no text for this page.")
        return text, data.get("id", ""), ""
    finally:
        if own_client:
            client.close()


def _download_stored_pdf(result: dict, client: httpx.Client) -> bytes:
    """Olostep keeps the fetched file at a hosted URL. For raw_pdf the file is the PDF, base64-encoded
    (checked against a direct download: byte-identical after decoding). Accept plain PDF bytes too."""
    hosted = next((v for k, v in result.items() if k.endswith("hosted_url") and isinstance(v, str) and v), None)
    if not hosted:
        raise OlostepError("Olostep did not return a stored copy of the PDF.")
    try:
        content = client.get(hosted, follow_redirects=True).content
    except httpx.HTTPError:
        raise OlostepError("Could not download Olostep's stored copy of the PDF.")
    if content.startswith(b"%PDF"):
        return content
    try:
        decoded = base64.b64decode(content, validate=False)
    except ValueError:
        decoded = b""
    if not decoded.startswith(b"%PDF"):
        raise OlostepError("Olostep's stored copy is not a PDF; the page could not be checked.")
    return decoded


def _pdf_text(pdf: bytes) -> str:
    import pypdf                                   # only this tool needs it
    reader = pypdf.PdfReader(io.BytesIO(pdf))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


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
    text, scrape_id, pdf_sha256 = fetch_page(url, api_key=api_key, client=client)
    report = verify(table, text)
    if report["rows_parsed"] == 0:
        raise OlostepError("Fetched the page but found no rate rows in it; the format is not one this checker reads.")
    record = {"source_url": url, "source_description": SOURCE_DESCRIPTION, "fetched_at": datetime.now().isoformat(timespec="seconds"),
              "fetched_via": ("Olostep /v1/scrapes, format raw_pdf, country IN; PDF text extracted locally with pypdf"
                              if pdf_sha256 else "Olostep /v1/scrapes, format markdown, country IN"),
              "olostep_scrape_id": scrape_id, "source_pdf_sha256": pdf_sha256 or None,
              "table_effective_from": table["effective_from"], "items_checked": len(report["results"]),
              "items_ok": sum(r["status"] == "ok" for r in report["results"]),
              "mismatches": report["mismatches"], "not_found": report["not_found"],
              "rows_parsed": report["rows_parsed"], "results": report["results"],
              "note": "An item is 'ok' when our slab appears among the rates the chart lists for its HSN heading. "
                      "Conditions such as 'pre-packaged and labelled' are not checked: a human reads the rows."}
    out.write_text(json.dumps(record, indent=2) + "\n")
    return record


def problems_since(previous: Optional[dict], record: dict) -> list:
    """What a monitor should alert on: slabs that no longer match, items missing from the chart, or an
    official chart whose content has changed since the last committed check (new notification?)."""
    found = [f"{m['item']} (HSN {m['hsn']}): our {m['our_slab']}% is not among the chart's {m['chart_rates_for_heading']}"
             for m in record.get("mismatches", [])]
    found += [f"{name}: its HSN heading was not found in the chart" for name in record.get("not_found", [])]
    old_hash, new_hash = (previous or {}).get("source_pdf_sha256"), record.get("source_pdf_sha256")
    if old_hash and new_hash and old_hash != new_hash:
        found.append(f"the official chart has changed since the check on {previous.get('fetched_at', '?')[:10]}: "
                     "re-check the slabs and commit the new data/rate_sources.json")
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify data/gst_rates.json against an official rate page via Olostep.")
    parser.add_argument("--url", default=DEFAULT_SOURCE)
    parser.add_argument("--strict", action="store_true",
                        help="exit with an error on any mismatch, or if the official chart changed since the last check")
    args = parser.parse_args()
    out = ROOT / "data" / "rate_sources.json"
    previous = json.loads(out.read_text()) if out.exists() else None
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
    if args.strict:
        found = problems_since(previous, record)
        for p in found:
            print(f"  ALERT: {p}")
        if found:
            raise SystemExit(1)
        print("Strict check passed: every slab matches and the official chart is unchanged.")


if __name__ == "__main__":
    main()
