# AI Bookkeeping Firm

## Problem

## Architecture

## Setup

## Evals

Measured, not claimed. `python evals/run_evals.py --version vN` runs the whole pipeline on 60 synthetic bills
(November 2026: 40 purchases, 20 sales, sales about 1.3x purchases) with 15 planted errors (3 wrong total,
3 invalid GSTIN, 3 old 12%/28% rate, 2 duplicate, 2 blurry, 2 rotated), and scores it against the ground truth in
`data/truth/`. Results are saved in `evals/results/`. The model reads are cached in `data/cache/`, so the numbers
below can be reproduced without calling the API. All 60 reads came from `gemini-3.5-flash-lite`, the fallback
model: the main model was failing when these runs were made.

| | v1 baseline | v2 + second look | v3 + second opinion |
|---|---|---|---|
| Fields correct, raw model reading | 99.3% | 99.3% | 99.3% |
| Fields correct, after GSTIN repairs | 99.7% | 99.8% | 99.8% |
| Planted data errors caught, right reason | 11/11 | 11/11 | 11/11 |
| Blurry / rotated bills pass (correct or flagged) | 4/4 | 4/4 | 4/4 |
| False flags on clean bills | 1/45 | 0/45 | 0/45 |
| Human-review rate | 23.3% | 21.7% | 21.7% |
| GST payable exact, all bills | no | no | no |
| GST payable exact, auto-processed bills only | yes | yes | yes |
| Pending bills (not in the figures) | 2 | 2 | 2 |
| Average read time per bill | 6.05 s | 5.92 s | 5.92 s |

What each version added: **v2** re-reads a bill from a sharpened, enlarged copy when validation finds a
reading-type problem (GSTIN checksum, unknown direction, unreadable date), and keeps the new reading only if it has
fewer such problems; it removed the one false flag. **v3** asks the main model for a second opinion on
low-confidence bills when that model is healthy, keeping the higher-confidence reading. It changed nothing here:
the reader reported at least 95% confidence on every bill, including the two blurry ones it misread, so no bill
fell under the 80% threshold. The feature is tested with fakes but has not yet been seen to help on real data.
Self-reported confidence did not predict misreads; the deterministic validators did the catching.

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
  official government rate page (only `https://*.gov.in` / `*.nic.in` are allowed) and gets the page text back.
  The default page is an *official state tax department compilation of GST rates* (the West Bengal Commercial Taxes
  Directorate's consolidated chart, which compiles the CBIC rate notifications), not a CBIC page. It then checks every item in `data/gst_rates.json` against the chart's rates for that item's HSN heading
  and saves the source URL, fetch date and any mismatches to `data/rate_sources.json`. It never sends anything
  about a business, person or GSTIN, and it is not used while processing bills. The tests run with a mocked
  Olostep response; a live check needs `OLOSTEP_API_KEY` in `.env`.
- Keploy (API record/replay tests): planned, will be credited here when used.

**Reference material**
- GST 2.0 rates (effective 22 Sep 2025) were checked against the GST Council FAQ and public news coverage. The GSTIN checksum algorithm is the standard published one. All shops, GSTINs, addresses and phone numbers in `data/` are generated and fictional.
- The receipt images use the Courier New font that ships with macOS; it is not bundled in this repo.

## Limitations

- **Synthetic data only.** 60 generated bills with one layout and a clean font. Real photos have shadows, skew,
  creases and many layouts; expect lower accuracy. All shops, GSTINs and numbers are fictional.
- **Small test set.** 60 bills and 15 planted errors say little about rare failures. Percentages move by several
  points when one bill changes.
- **The truth is our own.** The planted errors and the expected GST payable follow rules we wrote in `SPEC.md`.
- **Fallback model.** Every recorded read used the fallback model, not the main one.
- **Self-reported confidence is not trusted.** It was 95% or higher even on misread bills; the validators decide.
- **Simplified GST model.** All purchases are treated as eligible for credit unless flagged; no reverse charge,
  interest, late fee, blocked credit or place-of-supply rules beyond comparing state codes; tax is rounded per line.
  Credit is set against tax in the legal order (IGST credit first), with no other cross-head rules.
- **Rate table.** Slabs for our 28 catalogue items are checked against an official state tax department
  compilation of GST rates (West Bengal), which is "for reference only". The Olostep-based re-check
  (`tools/verify_rates.py`) is implemented and tested with a mocked response; its first live run is still pending.
- **Known blind spot.** An invalid GSTIN is caught by checksum only; a well-formed GSTIN of a business that does not
  exist would pass.
- **The agent prepares; it never files.** Nothing is sent to any portal.

## Future work

- Read the CBIC rate pages directly: the rate checker currently parses the state compilation's layout only.
- A stronger trigger for the second opinion: also use the main model on bills that still have reading problems
  after the sharpened re-read, since confidence alone did not predict misreads.
- Real bill photos, more layouts, and a larger labelled test set.
- FastAPI endpoints with Keploy record/replay tests, then deployment.
- Multi-month returns and a per-supplier master list for GSTIN suggestions (never auto-applied).
