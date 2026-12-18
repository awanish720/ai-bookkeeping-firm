# AI Bookkeeping Firm

[![tests](https://github.com/awanish720/ai-bookkeeping-firm/actions/workflows/tests.yml/badge.svg)](https://github.com/awanish720/ai-bookkeeping-firm/actions/workflows/tests.yml)

## Problem

Small GST-registered traders (roughly Rs. 40 lakh to Rs. 5 crore turnover: grocery wholesalers, hardware and
medical stores, on the regular scheme) and the CAs who look after many of them do their books from paper bills
and phone photos. Every month or quarter someone types those bills in by hand, and the typing and the paper itself
introduce errors that flow straight into the GST return: totals that do not add up, GSTINs that fail their
checksum, the old 12% and 28% rates still printed after the 22 September 2025 rate change, and the same bill
entered twice.

This project is an AI bookkeeping firm for that job. The owner uploads a month of bill images. The agent reads each
bill, checks it, posts the good ones to a ledger, sends doubtful ones to a human review queue with the reason, and
drafts a GSTR-3B-style return. **The agent prepares; it never files.** The draft is always labelled "Draft for
accountant approval", and an accountant reviews only the flagged items. See `SPEC.md` for the one-page spec.

Everything in this repository runs on **synthetic data**: generated shops, GSTINs, addresses and bills.

## Live demo

**Live demo: https://ai-bookkeeping-firm-gjgendne2e95ru4zs3pcgd.streamlit.app/** (hosted free on Streamlit Community
Cloud; see "Deploying the demo" in Setup). It is a demo with **synthetic bills only**. When it starts, the ledger is rebuilt from the 60 bundled bills and the committed readings in `data/cache`,
without calling the AI, so a restart resets it. Every visitor gets a private copy of the ledger, so approving or
rejecting a bill never changes what another visitor sees; "Reset my demo" undoes your own decisions.

The **Check a bill** tab is the only live AI feature: upload one bill image (PNG or JPG, up to 5 MB, 5 checks per
session) or pick a sample, and it shows what the agent *would* do. It never posts to the ledger. The owner summary
also calls the AI. Both draw on one shared hourly cap of AI calls (`MAX_AI_CALLS_PER_HOUR`, default 40), so a visitor
cannot use up the key by opening new sessions. The HTTP API is not deployed; it runs locally.

## Architecture

```
bill images
   |
   v
extract         Gemini vision reads one bill into a validated Pydantic object (cached on disk)
   |
   v
repair          fix a letter read as a digit in a GSTIN, only if the checksum then passes
   |
   v
second look     reading-type problems: re-read from a sharpened 2x copy, keep it only if better
second opinion  low confidence OR any failed check: re-read once with the main model when it is healthy
   |
   v
validate        plain Python: GSTIN checksum, totals and tax maths, current slabs, date, duplicates
   |
   +-- no issues --------------------------> ledger (SQLite)
   +-- any issue or low confidence --------> review queue, with reasons --(human approves)--> ledger
   |
   v
GST engine      plain Python, exact Decimal maths -> GSTR-3B-style draft + credit on hold
   |
   v
accountant approves        (nothing is ever filed)
```

| Part | Where | What it does |
|---|---|---|
| Orchestration | `agent/run.py` | Runs the steps above for a month, in parallel for reading and in bill order for deciding, and writes a JSON-lines trace to `traces/` |
| Model client | `agent/llm.py` | Gemini via `google-genai`: per-request retry on 429/500/503/504, one switch to the fallback model, a 60-second cool-down after a model fails, friendly errors, a clean stop when the daily quota runs out |
| GST engine | `agent/gst.py` | Output tax, input credit set against tax in the legal order (IGST credit first), credit on hold, pending bills, "payable if the held credit is approved" |
| Owner summary | `agent/summary.py` | Gemini words a short summary from numbers Python computed; any money figure not in the draft is rejected |
| Reading | `tools/extract.py` | The prompt, the Pydantic schema, image guardrails (empty or non-image files, non-bills), the on-disk cache |
| Checks | `tools/validate.py`, `tools/gst_rates.py` | Deterministic validators and the local slab table (`data/gst_rates.json`) |
| Repairs | `tools/normalize.py` | Safe GSTIN repairs; the client's own GSTIN is matched, suppliers never are |
| Ledger | `tools/ledger.py` | SQLite: posted bills, review queue, failures; money stored as exact decimal text; a unique index blocks double-posting |
| API | `app/api.py` | FastAPI: draft, review queue, approve/reject, check one bill without posting; optional `API_KEY` guards every route; GSTINs are masked |
| Rate check | `tools/verify_rates.py` | Verifies the slab table against the official chart through Olostep; `--strict` for the weekly monitor |
| UI | `app/streamlit_app.py` | Draft, review queue (approve or reject, draft recalculates), live agent trace, owner summary, evals |
| Synthetic data | `data/generate_bills.py` | Fixed-seed bills as images, ground-truth JSON, planted errors |
| Evals | `evals/run_evals.py` | Scores the agent against the ground truth, saves versioned results |

**Design rules**
- **The LLM reads; code calculates.** The model extracts fields and words the summary. Totals, tax, credit and net
  payable are deterministic Python.
- **Never auto-post a doubtful bill.** Low confidence or any failed check sends the bill to the review queue.
  When the agent cannot tell what a bill is, it leaves it out of the figures and lists it as pending.
- **Trace everything.** Each step logs tool, input, output, duration and model as a JSON line, and the UI replays it.
- **Never crash on a bad input.** Empty files, non-bills, a busy model or no internet become a message for that bill
  (or a failed count), and the rest of the run continues.
- **Guardrails.** The return is always a draft, and no action sends, files or pays anything.

## Setup

Needs Python 3.11 and a Gemini API key. Commands run from the repository root.

```bash
conda create -n homingo python=3.11      # or any Python 3.11 environment
conda activate homingo
pip install -r requirements.txt

cp .env.example .env                     # then edit .env
```

In `.env` set `GEMINI_API_KEY`, `GEMINI_MODEL` and `GEMINI_FALLBACK_MODEL` (use model names your key can access;
no model name is hard-coded). `MIN_CONFIDENCE` (default 0.80) is optional. `OLOSTEP_API_KEY` is needed only for the
rate check. `.env` is git-ignored; never commit it.

```bash
python data/generate_bills.py                # 60 synthetic bills (PNG) + ground truth; same seed, same bills
python -m agent.run --month 2026-11          # read, validate, post or send to review; prints posted / flagged / failed
python -m agent.gst --month 2026-11          # print the GSTR-3B-style draft (also saved to drafts/)
streamlit run app/streamlit_app.py           # the review UI
python evals/run_evals.py --version my-run   # score the agent against the ground truth (use a new name; it saves evals/results/<name>.json)
pytest -q                                    # unit tests (no network, no API key needed)
python -m tools.verify_rates                 # re-check the slab table against the official chart via Olostep
python -m tools.verify_rates --strict        # same, but fail if a slab stops matching or the chart changed
uvicorn app.api:app --port 8000              # the HTTP API; interactive docs at http://localhost:8000/docs
```

**Demo mode locally:** `DEMO_MODE=1 python -m app.demo && DEMO_MODE=1 streamlit run app/streamlit_app.py` runs the UI
exactly as the Space does (ledger rebuilt from the bundled bills and the cache, private copy per browser session).

**The API** (`app/api.py`): `GET /health`, `/months/{month}/summary`, `/months/{month}/draft`,
`/months/{month}/bills`, `/months/{month}/review`; `POST /review/{id}/approve` (optionally with a JSON body of corrections, see below) and `/reject`; `GET /months/{month}/edits` and `/months/{month}/audit`; and
`POST /bills/check?month=YYYY-MM` with raw image bytes, which reads and validates one bill and says what *would*
happen without posting anything. Empty files and non-images get a 400, non-bills a 422, an AI outage a 503.
No endpoint files anything. Set `API_KEY` in the environment and **every route, GET included**, then needs the header
`X-API-Key`; without it the API is open, which is fine on a laptop and not on the internet. GSTINs in responses are
always masked (first 2 and last 3 characters shown, e.g. `27**********1ZX`); the ledger itself keeps the full value.

**Edit, then approve.** In the UI tick *Correct fields before approving* on a queue item; in the API send a body to
`POST /review/{id}/approve`, e.g. `{"seller_gstin": "33NQZHM8469P9ZC", "lines": [{"index": 0, "qty": 20}]}`. The reviewer
corrects only what is *read* off the bill (invoice no, date, names, GSTINs, and per line item, qty, rate, GST %, amount).
Taxable value, CGST/SGST/IGST (by the corrected GSTINs), round-off and total are **recalculated in Python**, and
sending them is an error. The direction (purchase or sale) is re-derived, so fixing a misread GSTIN makes an
"unclear direction" bill approvable. The original reading stays in the review queue, the corrected bill is stored in
`review_edits` with a field-by-field list of changes (recalculated figures marked as derived), and the audit log gets an
`approved_with_edits` entry. Problems that remain after the correction are shown as warnings, not blockers.

**Docker** (`Dockerfile`, API dependencies only; secrets are passed at run time, never baked in):
```bash
docker build -t bookkeeping-api .
docker run -p 8000:8000 -v $PWD/.keploy-work:/data -e LEDGER_DB=/data/ledger.db bookkeeping-api
```

**Keploy API tests** (`keploy/test-set-0/`, 13 recorded cases, committed). The open-source Keploy build intercepts
traffic with eBPF, which is Linux-only, so on macOS it records the API running in Docker: start Docker Desktop and
install the Keploy CLI (releases at [github.com/keploy/keploy](https://github.com/keploy/keploy/releases), docs at [keploy.io](https://keploy.io/docs/server/installation/)), then:
```bash
scripts/keploy.sh build      # image, keploy-network, debugfs volume
scripts/keploy.sh test       # replay the recorded cases against a fresh container and a freshly seeded ledger
scripts/keploy.sh record     # record a new test set (reads and guardrail errors only)
```
The seed ledger is rebuilt from the cached model reads, so replay needs no API key. The recorded cases cover reads
and guardrail errors, which do not change the ledger; approve and reject are covered by `pytest`.

Notes
- **Cost and time.** A first full run makes about 60 Gemini calls (about 5 minutes on a free-tier key). Every
  reading is cached in `data/cache/`, so reruns are instant. If the daily quota runs out, the run stops cleanly
  and a later run resumes from the cache.
- **The cache and your machine.** A cached reading is reused only if the bill image is byte-identical. The images
  are drawn with the Courier New font that ships with macOS; on another system they can differ slightly, and the
  agent will then read them again through the API (which needs a key). To use the committed readings anywhere, point
  the agent at the bundled copies of the exact images: `python -m agent.run --month 2026-11 --bills-dir demo/bills`.
- **No key?** Without `GEMINI_API_KEY` the cached bills still run; the second opinion, which needs the main model,
  is reported as "unavailable" and the first reading stands.
- **Re-running a month is safe.** A bill that is already posted, approved or rejected is skipped (not even read
  again), so a human decision is never overwritten; pending and failed bills are redone. `--force` throws the month
  away and redoes everything. Every state change (posted, queued, approved, rejected, failed, and anything `--force`
  deletes) is appended to the `audit_log` table in `ledger.db` (git-ignored; set `LEDGER_DB` to use another path).
  The evals always use a throwaway ledger.
- **Switches.** `python -m agent.run` takes `--force`, `--no-second-look` and `--no-second-opinion`, and `--workers N` to
  change how many bills are read in parallel (default 2, which suits a free-tier key).

**Deploying the demo.** The UI runs in demo mode on any host (`DEMO_MODE=1`). Two routes are prepared:

*A. Streamlit Community Cloud (free, no Docker).* Push the repository to a public GitHub repo, then at
[share.streamlit.io](https://share.streamlit.io) choose "Create app": repository and branch `main`, main file
`app/streamlit_app.py`. Under "Advanced settings" pick Python 3.11 and paste the secrets as TOML:
```toml
GEMINI_API_KEY = "your key"
GEMINI_MODEL = "gemini-3.8-flash"
GEMINI_FALLBACK_MODEL = "gemini-3.5-flash-lite"
DEMO_MODE = "1"
```
The app builds its demo ledger on the first visit and writes only to the system temp folder, so a read-only app folder
is fine. `.streamlit/config.toml` limits uploads to 5 MB.

*B. Hugging Face Docker Space.* The Space is a separate repo that holds a small subset of this project, assembled by a
script that also scans the result for secrets. Note that running a Space on a free account needs available CPU quota; a
new account may have none and be asked to add credit.
```bash
pip install -U huggingface_hub               # includes hf-xet, which Hugging Face needs for binary files
hf auth login                                # paste a Write access token when asked
scripts/make_space.sh build/space            # copies the UI, agent, tools, cache, bundled bills; refuses if a key is in it
hf upload YOUR-HF-USER/ai-bookkeeping-firm build/space . --repo-type=space --commit-message "Deploy demo"
```
Use `hf upload`, not `git push`: Hugging Face rejects plain-git pushes of larger binary files (here the four bill images
over about 100 KB were refused) and asks for its Xet storage, which `hf upload` handles automatically. If the Space was
first created as a Static Space, add `--delete "index.html" --delete "style.css"` to remove the template files; the
`sdk: docker` line in the Space's README then switches it to Docker. Set `GEMINI_API_KEY`, `GEMINI_MODEL` and
`GEMINI_FALLBACK_MODEL` as Space secrets, never in the image. The Space's own Streamlit config
(`deploy/space/.streamlit/config.toml`) switches XSRF protection off, because file uploads fail inside the Spaces iframe
otherwise; the local config keeps it on.

Repository layout

```
agent/    run.py (orchestration), gst.py (GST engine), llm.py (model client), summary.py (owner summary)
tools/    extract.py, validate.py, normalize.py, gst_rates.py, ledger.py, verify_rates.py
data/     generate_bills.py, truth/ (ground truth, committed), cache/ (model readings, committed),
          bills/ (generated images, git-ignored), gst_rates.json, client.json
evals/    run_evals.py, results/ (one file per version)
app/      streamlit_app.py (UI), api.py (HTTP API)
keploy/   recorded Keploy API test cases (test-set-0)
scripts/  keploy.sh, api_traffic.sh, make_space.sh
deploy/   Hugging Face Space files (Dockerfile, README with Space settings, Streamlit config)
demo/     the 60 synthetic bill images bundled with the demo
.github/  workflows/tests.yml (pytest on every push, no API keys)
tests/    pytest tests
```

## Evals

Measured, not claimed. `python evals/run_evals.py --version vN` runs the whole pipeline on 60 synthetic bills
(November 2026: 40 purchases, 20 sales, sales about 1.3x purchases) with 15 planted errors (3 wrong total,
3 invalid GSTIN, 3 old 12%/28% rate, 2 duplicate, 2 blurry, 2 rotated), and scores it against the ground truth in
`data/truth/`. Results are saved in `evals/results/`. The model reads are cached in `data/cache/`, so the numbers
below can be reproduced without calling the API. All 60 reads came from `gemini-3.5-flash-lite`, the fallback
model: the main model was failing when these runs were made.

| | v1 baseline | v2 + second look | v3 + second opinion | v5 + trigger on failed checks |
|---|---|---|---|---|
| Fields correct, raw model reading | 99.3% | 99.3% | 99.3% | 99.3% |
| Fields correct, after GSTIN repairs | 99.7% | 99.8% | 99.8% | 99.8% |
| Planted data errors caught, right reason | 11/11 | 11/11 | 11/11 | 11/11 |
| Blurry / rotated bills pass (correct or flagged) | 4/4 | 4/4 | 4/4 | 4/4 |
| False flags on clean bills | 1/45 | 0/45 | 0/45 | 0/45 |
| Human-review rate | 23.3% | 21.7% | 21.7% | 21.7% |
| GST payable exact, all bills | no | no | no | no |
| GST payable exact, auto-processed bills only | yes | yes | yes | yes |
| Pending bills (not in the figures) | 2 | 2 | 2 | 2 |
| Average read time per bill | 6.05 s | 5.92 s | 5.92 s | 5.92 s |

What each version added: **v2** re-reads a bill from a sharpened, enlarged copy when validation finds a
reading-type problem (GSTIN checksum, unknown direction, unreadable date), and keeps the new reading only if it has
fewer such problems; it removed the one false flag. **v3** asked the main model for a second opinion on low-confidence bills when that model is healthy. In the first
version it **never fired**: the reader reported at least 95% confidence on every bill, including the two blurry ones it
misread (B009 was read as year 2024 with a wrong GSTIN), so no bill fell under the 80% threshold and the trigger
(confidence only) was blind. **v5 (after the judges' feedback)** fixes the trigger: the second opinion also fires when
the plain-Python checks fail, and the reading with fewer failed checks is kept (confidence only breaks a tie). It now
fires on 11 of the 60 bills, and the trace says why for each. **Result: no change in any number above.** In the final
run the main model (`gemini-3.8-flash`) re-read 7 of the 11 and kept its answer for none: it confirmed the first reading
on the bills that are genuinely wrong (bad checksum, wrong total, old rate), and on blurry B009 it misread the GSTIN
differently (3 failed checks against 2), so the first reading stood. For the other 4 the main model was unavailable
(it answered in 39 to 307 seconds, and a timeout puts it in a 60-second cool-down), so they got no opinion. The
feature is now shown to fire and to be harmless; it has not been shown to help. Self-reported confidence did not predict
misreads; the deterministic validators did the catching.

**GST payable, two ways.** Measured on all bills the draft is not an exact match (CGST and SGST output tax are
Rs. 509.30 short in total). Measured on the 47 bills the agent handled without a human, it is exact. The gap is
two blurry sales (B009 and B046) whose seller GSTIN and date the model misread, so they are listed as *pending* and
left out of the figures.

**Why pending is the safe behaviour.** When the agent cannot tell whether a bill is a purchase or a sale, or what
GSTIN and date it carries, any number it put in the return would be a guess, and a guess can be wrong in either
direction: a sale counted wrongly changes the tax collected, and a purchase counted wrongly can claim input credit
from a supplier nobody has verified, which can be challenged later. Leaving the bill out is reversible and visible:
the draft says "pending, NOT in the figures", names the bill and the reason, and an accountant can approve it in one
click. A silent error inside a return is neither. So an incomplete draft that says so is better than a complete one
that might be wrong. The same rule is why bills with an invalid GSTIN or an old rate have their credit held
rather than counted.

**Honest notes.** The first printout of v1 showed 75% field accuracy because of a bug in the eval itself (money
compared as text); it was fixed, tested, and v1 was re-scored from the same cached reads. The GSTIN repair step
(fixing a letter read as a digit, accepted only if the checksum then passes) changed 8 of 60 bills in the last run,
which is why raw and repaired accuracy are reported separately.

### Other bill layouts

After the judges asked about layouts other than our one receipt, `python data/generate_layouts.py` renders 20 of the
same bills (all 11 planted data errors, the originals the duplicates copy, and clean bills) as a **thermal till
receipt** (narrow, Monaco font, faded, streaky, speckled, slightly skewed) and as an **A4 tax invoice** (Arial, boxed
header and ruled table, scanner noise, shadow, skew; saved as a JPEG scan). The images are committed in
`data/layouts/` with their cached readings, so `python evals/run_layout_evals.py --version layouts-v1` reproduces the
table without an API key. Same 20 bills, so the same ground truth:

| 20 bills per layout | original receipt | thermal receipt | A4 tax invoice |
|---|---|---|---|
| Fields correct, final | 100.0% | 99.8% | 100.0% |
| Fields correct, raw model reading | 99.7% | 99.5% | 100.0% |
| Bills with every field right | 20/20 | 19/20 | 20/20 |
| Planted data errors caught, right reason | 11/11 | 11/11 | 11/11 |
| False flags on clean bills | 0/9 | 0/9 | 0/9 |
| Bills posted with a wrong field and no flag | 0 | 1 | 0 |
| Average read time per bill | 6.31 s | 5.78 s | 4.04 s |

The one miss is real and instructive: on the thermal receipt the invoice number `GCO/0252` (letter O) was read as
`GC0/0252` (zero) and posted without a flag, because no validator can know an invoice number is wrong. The reader read
all three layouts well; with 20 bills and these gentle synthetic distortions this is a smoke test of layout
robustness, not proof, and real photographs will be harder. The second opinion was mostly unavailable during these
runs (the main model was slow and in cool-down), and it kept nothing where it did run.

## How we use Olostep

GST slabs change by government notification, and a bookkeeping agent is only as good as its rate table. We use
[Olostep](https://www.olostep.com) to tie that table to an **official government source** and keep it tied:

1. **Verify.** `python -m tools.verify_rates` fetches the official consolidated GST rate chart (an official state tax
   department compilation of GST rates, West Bengal, compiled from the CBIC notifications) through Olostep and checks
   every slab in `data/gst_rates.json` against the chart's rates for that item's HSN heading. **Last run: 28 of 28
   match.** The source URL, fetch time, Olostep scrape id and the PDF's SHA-256 are saved in `data/rate_sources.json`.
2. **Enforce.** The validator uses the verified table on every bill line: a real slab that is wrong for the item
   (say 18% on rice) is flagged `rate_mismatch`, and the GST engine treats it like an abolished rate: purchase
   credit is held, a sale counts at the correct slab. (Unit-tested; the 15 planted errors do not include this case,
   so the evals neither prove nor disprove it, and it raised no false flags on the 60 real readings.)
3. **Show.** Every draft, API response, agent trace and the UI's "Rate sources" panel says which official source the
   slabs were verified against and when. The draft warns if that check is missing, failed, or more than 30 days old.
4. **Monitor.** A weekly GitHub Actions job (`.github/workflows/rates-monitor.yml`) re-fetches the chart through Olostep
   with `--strict` and **fails if a slab stops matching or the official chart's content changes** (new notification),
   so a rate change cannot slip by unnoticed. It needs the repository secret `OLOSTEP_API_KEY` (GitHub: Settings,
   Secrets and variables, Actions); without it the job skips with a warning. About one Olostep request per week.

**Boundaries.** Only official `https://*.gov.in` / `*.nic.in` pages can be fetched. Nothing about any business,
person or GSTIN is ever sent to Olostep, and it is not used while reading bills.

**What it took.** From Olostep's default region the government site timed out, so requests are routed through India
(`country: IN`). Olostep returns a PDF's raw bytes rather than its text, so the tool asks for the original file
(`raw_pdf`), decodes Olostep's stored copy (byte-identical to a direct download, checked by SHA-256) and reads the
text locally with `pypdf`.

## Credits

Every open-source library, API, model and AI tool used in this project. Updated whenever a dependency is added.

**AI coding tool**
- [Claude Code](https://claude.com/claude-code) (Anthropic, Claude Opus 5.5): used as a coding assistant throughout the build. The author reviewed and runs every step.

**AI model and API**
- Google Gemini via the [`google-genai`](https://pypi.org/project/google-genai/) SDK: vision extraction and plain-language summaries (model names set in `.env`).

**Python libraries** (see `requirements.txt`)
- [Pillow](https://pypi.org/project/pillow/): draws the synthetic bill images, blur and rotation.
- [Pydantic](https://pypi.org/project/pydantic/): structured data and LLM output schemas.
- [python-dotenv](https://pypi.org/project/python-dotenv/): loads settings and keys from `.env`.
- [Streamlit](https://pypi.org/project/streamlit/): the review UI.
- [pypdf](https://pypi.org/project/pypdf/): reads the text of the official GST rate chart (a PDF) for the rate check.
- [pandas](https://pypi.org/project/pandas/): tables in the review UI.
- [HTTPX](https://pypi.org/project/httpx/): HTTP calls to the Olostep API (also used by the Gemini SDK).
- [FastAPI](https://pypi.org/project/fastapi/) and [Uvicorn](https://pypi.org/project/uvicorn/): the API.
- [pytest](https://pypi.org/project/pytest/): unit tests.
- Python standard library: `decimal`, `random`, `json`, `dataclasses`, `sqlite3` and others.

**Partner tools**
- [Olostep](https://www.olostep.com) (web scraping API): `tools/verify_rates.py` sends Olostep the URL of an
  official government rate page (only `https://*.gov.in` / `*.nic.in` are allowed) and gets the page back. The default
  page is an *official state tax department compilation of GST rates* (the West Bengal Commercial Taxes Directorate's
  consolidated chart, which compiles the CBIC rate notifications), not a CBIC page. It is an 86-page PDF: Olostep fetches
  the original file (format `raw_pdf`, routed through India with `country: IN`, because from its default region the site
  timed out), the tool decodes Olostep's stored copy and reads the text locally with `pypdf`, then checks every item in
  `data/gst_rates.json` against the chart's rates for that item's HSN heading. The source URL, fetch date, Olostep scrape
  id, the PDF's SHA-256 and any mismatches are saved to `data/rate_sources.json`. **Last run (5 Dec 2026): 28 of 28 items
  match, 0 mismatches.** It never sends anything about a business, person or GSTIN, and it is not used while processing
  bills. The tests run with a mocked Olostep response; a live check needs `OLOSTEP_API_KEY` in `.env`.
- [Keploy](https://github.com/keploy/keploy) (open-source API test tool, v3.7.42, binary from its GitHub releases; docs at [keploy.io](https://keploy.io)): records real HTTP calls to the API as test cases
  and replays them against a fresh container. `scripts/keploy.sh` drives it; the 13 recorded cases are in
  `keploy/test-set-0/`. It runs the API inside Docker on macOS. It records nothing about business data beyond the
  synthetic ledger, and makes no outbound calls in the recorded cases.
- [Docker](https://www.docker.com): runs the API in a container for Keploy, and the UI in the Hugging Face Space.
- [Streamlit Community Cloud](https://streamlit.io/cloud): hosts the live demo.
- [Hugging Face Spaces](https://huggingface.co/docs/hub/spaces) (Docker SDK): an alternative host; the Space files are in
  `deploy/space/` (not running: the account had no CPU quota).
- [GitHub Actions](https://docs.github.com/actions): runs the tests on every push.
- [Playwright](https://playwright.dev) (Python): used to test the running demo in a real browser during development;
  not a dependency of the project.

**Reference material**
- GST 2.0 rates (effective 22 Sep 2025) were checked against the GST Council FAQ and public news coverage. The GSTIN checksum algorithm is the standard published one. All shops, GSTINs, addresses and phone numbers in `data/` are generated and fictional.
- The receipt images use the Courier New font that ships with macOS; it is not bundled in this repo.

## Limitations

- **Synthetic data only.** 60 generated bills in one receipt layout, plus 20 of them re-drawn as a thermal receipt and
  an A4 invoice (see Other bill layouts). Real photos have shadows, skew, creases and many layouts; expect lower accuracy. All shops, GSTINs and numbers are fictional.
- **Small test set.** 60 bills and 15 planted errors say little about rare failures. Percentages move by several
  points when one bill changes.
- **The truth is our own.** The planted errors and the expected GST payable follow rules we wrote in `SPEC.md`.
- **Fallback model.** Every recorded read used the fallback model, not the main one.
- **Self-reported confidence is not trusted.** It was 95% or higher even on misread bills; the validators decide.
- **Simplified GST model.** All purchases are treated as eligible for credit unless flagged; no reverse charge,
  interest, late fee, blocked credit or place-of-supply rules beyond comparing state codes; tax is rounded per line.
  Credit is set against tax in the legal order (IGST credit first), with no other cross-head rules.
- **Rate table: 150 items, two levels of checking.** The table has the 28 catalogue items plus 122 common shop items
  (groceries, personal care, stationery, hardware, a few medical and electrical goods) added with
  `python -m tools.add_rate_items`. Each added item is kept only if a row of the official chart under its HSN heading
  carries its slab and names the item (the row is stored as `basis`); conditional rates are handled by naming the item
  for the condition ("Basmati Rice 5kg" is pre-packaged). All 150 match the chart when it is read directly, but the
  Olostep fetch timed out on every attempt on 18 Dec 2026, so only the original 28 have the Olostep-recorded check
  (`data/rate_sources.json`); the draft says so ("122 items added after the last Olostep check") until
  `python -m tools.verify_rates` succeeds again. The PDF read directly has the same SHA-256 as the copy Olostep
  fetched on 5 Dec. Items not in the table are never guessed: the validator does not judge them, and a bill whose
  old rate cannot be corrected stays pending.
- **Rate table (original 28).** Slabs for our 28 catalogue items are checked against an official state tax department
  compilation of GST rates (West Bengal), which is "for reference only". The live Olostep re-check on 5 Dec 2026 found
  all 28 slabs among the chart's rates for their HSN headings; it cannot read conditions such as "pre-packaged and
  labelled" (rice, for example, is 0% loose and 5% packaged), so a human still reads the matched rows.
- **Known blind spot.** An invalid GSTIN is caught by checksum only; a well-formed GSTIN of a business that does not
  exist would pass.
- **API security.** There are no user accounts. Optional `API_KEY` protects every route (reads and decisions) with a single shared key;
  only the docs pages stay open. GSTINs are masked in responses. Put it behind real authentication before it
  holds real data.
- **Rate monitoring watches one URL.** If the state publishes a new compilation at a new address, the monitor will
  not find it by itself; the URL in `tools/verify_rates.py` has to be updated by hand.
- **Keploy coverage.** The recorded cases cover reads and guardrail errors only (13 cases). Keploy's comparison also
  tolerates fields added to a response (it checks the recorded ones), so new fields need a re-recording to be covered. Anything that changes the
  ledger, and the endpoint that calls the AI model, is tested with `pytest` and fakes instead, because their
  results are not repeatable across replays. Recording on macOS needs Docker.
- **The demo spends a shared key.** The live demo uses one Gemini key for the live "Check a bill" tab and the owner
  summary. The 5-checks-per-session limit is easy to dodge by refreshing the page, so the real protection is the one
  hourly cap shared by all visitors (default 40 AI calls per hour); beyond that the demo answers with a plain version
  or asks the visitor to wait. Free hosting sleeps when the app is idle, so the first visit may take a moment, and a restart resets the demo.
- **The Hugging Face Space turns off XSRF protection** (needed for uploads inside the Spaces iframe). The app has no logins or
  cookies to protect, which is why this is acceptable here, and it must not be copied to an app that has them.
- **The agent prepares; it never files.** Nothing is sent to any portal.

## Future work

- Read the CBIC rate pages directly: the rate checker currently parses the state compilation's layout only.
- Real bill photos, more layouts, and a larger labelled test set.
- Deploy the HTTP API, with real authentication in front of it.
- Workflow automation with [n8n](https://n8n.io): watch a folder or an email inbox for new bill photos, send each to
  the API's `/bills/check`, and notify the accountant when the review queue is not empty.
- Multi-month returns and a per-supplier master list for GSTIN suggestions (never auto-applied).
