# SPEC: AI Bookkeeping Firm

**The agent prepares; it never files.**

## User
Small GST traders on the regular scheme, with roughly ₹40 lakh to ₹5 crore turnover (grocery wholesalers,
hardware and medical stores), and the CAs who handle many such clients. Out of scope: composition-scheme
and unregistered shops.

## Pain point
Bills arrive as paper or photos. Owners or CAs type them in by hand every month or quarter. Typing and
paper errors (wrong totals, invalid GSTINs, old 12%/28% rates, duplicate bills) flow into the return and
make it wrong.

## What the agent does
```
bill photos -> extract -> validate -> confident and valid? -> yes: ledger
                                                           -> no: review queue (with reason)
ledger -> GST engine -> GSTR-3B-style draft + owner summary -> accountant approves
```

## Tools
| Tool | Job |
|---|---|
| `extract_bill` | Gemini vision reads a bill image into structured fields plus a confidence score |
| Validators | GSTIN checksum, bill total, tax maths (CGST+SGST vs IGST), current slab (0/5/18/40), right slab for the item (rate table verified via Olostep), duplicates |
| Ledger | SQLite store for approved bills |
| GST engine | Plain Python: output tax minus input tax credit, per tax head |
| Review queue | Holds flagged bills with the reason until a human decides |

Rule: the LLM reads and writes the summary; code does all the arithmetic.

## Definition of done
A month of synthetic bills becomes a ledger plus a GSTR-3B-style draft labelled "Draft for accountant
approval". Every bill is either posted or waiting in the review queue. Flagged bills wait for human
approval. Nothing is ever filed, sent or paid.

## Failure behaviour
- Low confidence or any failed check: the bill goes to the review queue with the reason. Doubtful bills
  are never auto-posted.
- Model overloaded (429/500/503): retry, then switch once to the fallback model.
- No internet, empty file, or a non-bill image: a friendly message, never a crash.

## Eval metrics
Run on 60 synthetic bills for Nov 2026 (about 40 purchases, 20 sales) with 15 planted errors:
3 wrong total, 3 invalid GSTIN, 3 old rate, 2 duplicate, 2 blurry, 2 rotated.

1. Field-level extraction accuracy (against the printed values in `data/truth/`)
2. Exact-match GST payable for the month
3. Catch rate of the 15 planted errors
4. False-flag rate (clean bills sent to review)
5. Human-review rate
6. Average latency per bill

No numeric targets are set yet; the README reports whatever the runs give.

Image-defect bills (2 blurry, 2 rotated) pass on a correct extraction OR a review flag, and are reported
as their own small group in the evals.

## Expected GST payable (the rule the truth files encode)
"Expected" means what the draft shows BEFORE the accountant acts. Per bill (`expected` in `data/truth/`):
- **Duplicate:** counts once (the copy is excluded and flagged).
- **Purchase with an invalid GSTIN:** no input tax credit; held for review.
- **Bill charging an old 12%/28% rate:** no input credit; held for review. A *sale* with an old rate has
  no credit to hold, so it counts in output tax at the correct slab and is flagged.
- **Wrong slab for the item** (a current slab, but not the one the verified rate table gives that item, e.g. 18% on
  rice): treated like an old rate. Purchase credit is held; a sale counts at the correct slab; the bill is flagged.
- **Wrong total:** use the correct line-item amounts and flag the bill.
- **Image-defect bills:** counted normally (the data on them is correct).
- The draft also shows **credit on hold**, so the accountant sees what changes if they approve.

Input credit is set against output tax in the order the GST rules require: IGST credit first against IGST,
then CGST, then SGST; CGST credit against CGST, then IGST; SGST credit against SGST, then IGST. What remains
is net payable in cash; unused credit is carried forward. The expected monthly figures are in
`data/truth/_manifest.json` (`expected_draft`). The synthetic month has sales of about 1.3x purchases, so
net GST is payable.
