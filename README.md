# AI Bookkeeping Firm

## Problem

## Architecture

## Setup

## Evals

## Credits

Every open-source library, API, model and AI tool used in this project. Updated whenever a dependency is added.

**AI coding tool**
- [Claude Code](https://claude.com/claude-code) (Anthropic, model Claude Sonnet 5.5): used as a coding assistant throughout the build. The author reviewed and runs every step.

**AI model and API**
- Google Gemini via the [`google-genai`](https://pypi.org/project/google-genai/) SDK: vision extraction and plain-language summaries (model names set in `.env`).

**Python libraries** (see `requirements.txt`)
- [Pillow](https://pypi.org/project/pillow/): draws the synthetic bill images, blur and rotation.
- [Faker](https://pypi.org/project/Faker/): in `requirements.txt` for synthetic data; not used yet.
- [Pydantic](https://pypi.org/project/pydantic/): structured data and LLM output schemas.
- [python-dotenv](https://pypi.org/project/python-dotenv/): loads settings and keys from `.env`.
- [Streamlit](https://pypi.org/project/streamlit/): the review UI.
- [FastAPI](https://pypi.org/project/fastapi/) and [Uvicorn](https://pypi.org/project/uvicorn/): the API.
- [pytest](https://pypi.org/project/pytest/): unit tests.
- Python standard library: `decimal`, `random`, `json`, `dataclasses`, `sqlite3` and others.

**Partner tools**
- [Olostep](https://www.olostep.com) (web scraping API): `tools/verify_rates.py` sends Olostep the URL of an
  official public GST rate chart (only `https://*.gov.in` / `*.nic.in` pages are allowed) and gets the page text
  back. It then checks every item in `data/gst_rates.json` against the chart's rates for that item's HSN heading
  and saves the source URL, fetch date and any mismatches to `data/rate_sources.json`. It never sends anything
  about a business, person or GSTIN, and it is not used while processing bills. The tests run with a mocked
  Olostep response; a live check needs `OLOSTEP_API_KEY` in `.env`.
- Keploy (API record/replay tests): planned, will be credited here when used.

**Reference material**
- GST 2.0 rates (effective 22 Sep 2025) were checked against the GST Council FAQ and public news coverage. The GSTIN checksum algorithm is the standard published one. All shops, GSTINs, addresses and phone numbers in `data/` are generated and fictional.
- The receipt images use the Courier New font that ships with macOS; it is not bundled in this repo.

## Limitations

## Future work
