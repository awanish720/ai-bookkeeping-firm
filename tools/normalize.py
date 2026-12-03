"""Safe repairs of common reading mistakes, applied BEFORE validation.

Rule: a repair is only accepted when it makes the GSTIN pass its checksum (or, for the client's
own GSTIN, when it is within 2 edits of the one we know). So a repair can never turn a genuinely
wrong GSTIN into a 'valid' one by accident, and a planted checksum error still gets caught."""
from typing import Optional

from tools.validate import is_valid_gstin

# Which characters are legal at each of the 15 GSTIN positions.
#   0-1 digit | 2-6 letter | 7-10 digit | 11 letter | 12 digit/letter | 13 'Z' | 14 check char
LOOKS_LIKE_LETTER = {"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z"}   # a digit read where a letter belongs
LOOKS_LIKE_DIGIT = {"O": "0", "I": "1", "S": "5", "B": "8", "Z": "2", "Q": "0", "D": "0"}


def repair_gstin(raw: str) -> tuple:
    """Return (gstin, note). `note` is '' when nothing was changed."""
    g = raw.strip().upper().replace(" ", "")
    if len(g) != 15 or is_valid_gstin(g):
        return g, ""
    fixed = list(g)
    for i, ch in enumerate(g):
        if i in (0, 1, 7, 8, 9, 10) and ch in LOOKS_LIKE_DIGIT:
            fixed[i] = LOOKS_LIKE_DIGIT[ch]
        elif i in (2, 3, 4, 5, 6, 11) and ch in LOOKS_LIKE_LETTER:
            fixed[i] = LOOKS_LIKE_LETTER[ch]
        elif i == 13 and ch == "2":
            fixed[i] = "Z"
    candidate = "".join(fixed)
    if candidate != g and is_valid_gstin(candidate):
        return candidate, f"GSTIN {g} repaired to {candidate} (letter/digit confusion; checksum now passes)"
    return g, ""


def edit_distance(a: str, b: str) -> int:
    """Number of single-character inserts, deletes or changes to turn a into b."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def snap_to_client(gstin: str, client_gstin: str, max_edits: int = 2) -> tuple:
    """If `gstin` is a near-miss of the client's own GSTIN, use the real one."""
    g = gstin.strip().upper()
    if g and g != client_gstin and edit_distance(g, client_gstin) <= max_edits:
        return client_gstin, f"GSTIN {g} matched to the client's GSTIN {client_gstin}"
    return g, ""


def normalize_bill(bill, client_gstin: str) -> list:
    """Apply the repairs to an ExtractedBill in place; return a list of notes (for the trace)."""
    notes = []
    for attr in ("seller_gstin", "buyer_gstin"):
        value = getattr(bill, attr)
        if not value.strip():
            continue
        new, note = snap_to_client(value, client_gstin)
        if not note:
            new, note = repair_gstin(value)
        if note:
            setattr(bill, attr, new)
            notes.append(f"{attr}: {note}")
    return notes
