# CLAUDE.md: AI Bookkeeping Firm (Homingo Hackathon, Edition 01)

## What this project is
A solo entry in the Homingo Hackathon, track A2 ("The full-stack AI firm"), built by Awanish Raj.

An AI bookkeeping firm for small Indian shops (kirana stores). The owner uploads a month of bill photos.
The agent reads each bill, validates it, posts it to a ledger, computes GST and drafts a monthly
GSTR-3B-style return. A human accountant reviews only flagged items and approves the draft.
**The agent prepares; it never files.**

Pipeline:
```
bill photos → extract (vision LLM) → validate (tools) → confident and valid?
   yes → ledger (SQLite)            no → human review queue → (approved) → ledger
ledger → GST engine (plain Python) → return draft + owner summary → accountant approves
```

## How to work with me (learning mode, important)
I'm learning agent engineering through this build, and I must be able to explain every line to judges.
- Work in **small steps**. One file or one function at a time, then stop.
- Before writing code, give a 3–5 line plan. After writing, explain the key ideas in plain words
  (what it does, why this design, what could go wrong).
- Write clear comments for non-obvious logic. No clever one-liners.
- After each step, tell me the exact command to run and what output to expect.
- Don't build ahead of the current day's step in `PLAN.md` / the daily plan. Ask before adding features.
- At the end of each step, ask me 2 short questions to check I understood. Then suggest a commit message.
- If you're unsure about a library API or model name, say so and check (docs or `pip show`),
  don't guess.

## Hackathon rules (must follow, breaking one means disqualification)
1. Code is written during the build phase (21 Nov–6 Dec 2026). Don't paste in large code from elsewhere.
2. Credit every open-source library, public API, pre-trained model and AI coding tool in README `## Credits`.
   When you add a dependency, also add it to Credits.
3. **Synthetic data only.** Never real bills, real people, real businesses or real GSTINs. All names,
   addresses, phone numbers and GSTINs are generated and clearly fictional.
4. Never commit secrets. Keys live in `.env` (gitignored); `.env.example` has placeholders.
5. Be honest: README numbers must come from actual eval runs.

## Tech stack
- Python 3.11, conda env `homingo`
- LLM: Google Gemini via `google-genai`. Model names come from `.env`:
  `GEMINI_MODEL` (e.g. gemini-3.8-flash) and `GEMINI_FALLBACK_MODEL` (e.g. gemini-3.5-flash).
  Never hard-code model names.
- Pydantic for all structured data; `response_schema` for LLM JSON output
- SQLite for the ledger, Streamlit for the UI, FastAPI for the API, pytest for tests
- Pillow for synthetic bills (hand-written name lists, no Faker)
- Partner tools: Keploy (API record/replay tests), Olostep (fetch public GST rate pages, cached)

## Repo layout
```
agent/      run.py (orchestration), gst.py (GST engine), llm.py (client, retry, fallback)
tools/      extract.py, validate.py, gst_rates.py, ledger.py
data/       generate_bills.py, bills/ (PNGs), truth/ (ground-truth JSON)
evals/      run_evals.py, results/ (one file per version)
app/        streamlit_app.py, api.py (FastAPI)
tests/      pytest unit tests
```

## Design rules
- **LLM reads, code calculates.** The LLM extracts fields and writes the plain-language summary.
  All arithmetic (totals, tax, ITC, net payable) is deterministic Python. Never ask the LLM for maths.
- **Reliability:** use the retry/fallback client in `agent/llm.py`: the SDK's `HttpRetryOptions` for
  429/500/503 per request, then switch to the fallback model once. Catch connection errors and return a
  friendly message, never a crash.
- **Confidence + review:** every extracted bill gets a confidence score. Low confidence or any failed
  check → human review queue with the reason. Never auto-post doubtful bills.
- **Trace everything:** log each step (tool, input summary, output summary, duration, model) as JSON lines
  so the UI can show the agent's reasoning live.
- **Guardrails:** reject non-bill images and empty files with a clear message; the return draft is always
  labelled "Draft for accountant approval"; no action that sends, files or pays anything.

## GST domain facts (use these, not older knowledge)
- Current slabs since 22 Sep 2025 (GST 2.0): **0% (nil), 5%, 18%, 40%**. The old 12% and 28% slabs are gone.
  Treat 12% or 28% on a bill dated after 22 Sep 2025 as a validation flag.
- Intra-state sale (supplier and buyer in the same state): tax splits equally into CGST + SGST.
  Inter-state: IGST only.
- Net GST payable = output tax (on sales) − input tax credit (on eligible purchases), per tax head.
- GSTIN = 15 chars: 2-digit state code + 10-char PAN (5 letters, 4 digits, 1 letter) + entity char
  (1-9 or A-Z) + 'Z' + checksum char. Implement the standard checksum. Generated GSTINs must pass it,
  except deliberately planted invalid ones.
- This is a simplified model for a demo. List simplifications in README "Limitations".

## Evals (the core of our pitch: "our agent is measured")
`evals/run_evals.py` runs the full pipeline on all synthetic bills and reports:
field-level extraction accuracy, exact-match GST payable per month, catch rate of planted errors,
false-flag rate, human-review rate, average latency. Save results to `evals/results/vN.json`
and print a table comparing versions.

## Commands
```bash
conda activate homingo
python data/generate_bills.py          # make synthetic bills + truth files
python -m agent.run --month 2026-11    # run the agent on a month
pytest -q                              # unit tests
python evals/run_evals.py              # evals
streamlit run app/streamlit_app.py     # UI
```

## Commit style
Small commits, present tense: `add GSTIN checksum validator`, `fix CGST split rounding`.
