"""Two more bill layouts, to test the reader on something other than our one receipt style.

    python data/generate_layouts.py

THERMAL  a narrow 58 mm till receipt: small monospace font (Monaco), faded and streaky, speckled, slightly skewed.
A4       a full-page tax invoice: proportional font (Arial), boxed header and a ruled table, scanner noise, shadow
         along one edge, a slight skew.

The SAME bills as data/bills (so the same ground truth in data/truth/), 20 of them: every planted data error
(wrong total, invalid GSTIN, old rate, duplicate) with the original a duplicate copies, topped up with clean bills.
Blurry/rotated bills are left out: these layouts bring their own noise. Files are named T_B003.png / A_B003.jpg so
their cached readings (data/cache/T_B003.json ...) can never collide with the original bills'. Output goes to
data/layouts/thermal and data/layouts/a4 and IS committed: the images depend on installed fonts, and committing them
lets the cached readings be reused on any machine. Same seed, same files."""
import random
import sys
import textwrap
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from data.generate_bills import fmt_qty, make_planted_bills            # noqa: E402

OUT = Path(__file__).parent / "layouts"
LAYOUTS = {"thermal": ("T_", "png"), "a4": ("A_", "jpg")}      # the A4 "scan" is a JPEG, as scans are (and it is small)
SUBSET_SIZE = 20
SEED = 2026

MONO = ["/System/Library/Fonts/Monaco.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"]
SANS = ["/System/Library/Fonts/Supplemental/Arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
SANS_BOLD = ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]


def font(candidates: list, size: int) -> ImageFont.FreeTypeFont:
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


def pick_subset(bills: list) -> list:
    """Every planted data-error bill, the originals the duplicates copy, then clean bills spread across the month."""
    by_id = {b.bill_id: b for b in bills}
    chosen = {b.bill_id for b in bills if b.error and b.error["type"] in ("wrong_total", "invalid_gstin", "old_rate", "duplicate")}
    chosen |= {by_id[b].bill_id for b in [by_id[i].error["duplicate_of"] for i in list(chosen) if by_id[i].error["type"] == "duplicate"]}
    clean = [b.bill_id for b in bills if not b.error and b.bill_id not in chosen]
    need = SUBSET_SIZE - len(chosen)
    step = len(clean) / need
    chosen |= {clean[int(i * step)] for i in range(need)}
    return [by_id[i] for i in sorted(chosen)]


# ------------------------------------------------------------------ thermal ----

THERMAL_CHARS = 32


def thermal_lines(bill) -> list:
    W, rule = THERMAL_CHARS, "-" * THERMAL_CHARS
    two = lambda a, b: a + " " * max(1, W - len(a) - len(b)) + b
    out = [("TAX INVOICE".center(W), True)]
    out += [(t.center(W), True) for t in textwrap.wrap(bill.seller.name, W)]
    out += [(t.center(W), False) for t in textwrap.wrap(bill.seller.address, W)]
    out += [(f"Ph {bill.seller.phone}".center(W), False), (f"GSTIN {bill.seller.gstin}".center(W), False), (rule, False),
            (f"Inv No: {bill.invoice_no}", False), (f"Date  : {bill.date.strftime('%d-%m-%Y')}", False), (rule, False),
            ("BILL TO", True)]
    out += [(t, False) for t in textwrap.wrap(bill.buyer.name, W)]
    if bill.buyer.gstin:
        out.append((f"GSTIN {bill.buyer.gstin}", False))
    out += [(rule, False), (two("ITEM / QTY x RATE", "AMT  GST%"), True), (rule, False)]
    for l in bill.lines:
        out += [(t, False) for t in textwrap.wrap(l.item_name, W)]
        out.append((two(f" {fmt_qty(l.qty)}{l.unit} x {l.rate:.2f}", f"{l.taxable:.2f} {l.slab}%"), False))
    out += [(rule, False), (two("Taxable", f"{bill.taxable_total:.2f}"), False)]
    if bill.interstate:
        out.append((two("IGST", f"{bill.igst_total:.2f}"), False))
    else:
        out += [(two("CGST", f"{bill.cgst_total:.2f}"), False), (two("SGST", f"{bill.sgst_total:.2f}"), False)]
    out += [(two("Round off", f"{bill.round_off:+.2f}"), False), (rule, False),
            (two("TOTAL Rs", f"{bill.total:.2f}"), True), (rule, False),
            ("THANK YOU".center(W), False), ("*** SYNTHETIC SAMPLE ***".center(W), True)]
    return out


def render_thermal(bill, rng: random.Random) -> Image.Image:
    reg = font(MONO, 15)
    cw = reg.getlength("M")
    lh, margin = 19, 14
    lines = thermal_lines(bill)
    img = Image.new("L", (int(THERMAL_CHARS * cw) + 2 * margin, len(lines) * lh + 2 * margin), 238)
    d = ImageDraw.Draw(img)
    y = margin
    for text, bold in lines:
        ink = 55 if bold else 85                       # thermal print is grey, never black
        d.text((margin, y), text, font=reg, fill=ink)
        if bold:                                       # fake bold: strike twice, one pixel apart
            d.text((margin + 1, y), text, font=reg, fill=ink)
        y += lh
    a = np.asarray(img, dtype=np.float32)
    h, w = a.shape
    rs = np.random.RandomState(rng.randrange(2 ** 31))
    a += rs.normal(0, 7, a.shape)                                        # paper speckle
    a += (rs.rand(1, w) < 0.04) * rs.uniform(-22, 0, (1, w))             # a few vertical print-head streaks
    a *= np.linspace(1.0, rng.uniform(0.84, 0.94), w)[None, :]           # fades towards the right edge
    a += rs.uniform(-6, 6, (h, 1))                                       # uneven feed, row by row
    img = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.7))
    return img.rotate(rng.uniform(-1.2, 1.2), resample=Image.BICUBIC, expand=True, fillcolor=200).convert("RGB")


# ----------------------------------------------------------------------- A4 ----

def render_a4(bill, rng: random.Random) -> Image.Image:
    W, H = 1100, 1500
    img = Image.new("RGB", (W, H), (252, 252, 250))
    d = ImageDraw.Draw(img)
    f_title, f_b, f, f_s = font(SANS_BOLD, 38), font(SANS_BOLD, 22), font(SANS, 21), font(SANS, 18)
    ink, grid = (30, 30, 36), (120, 120, 130)
    L, R = 60, W - 60

    d.text((L, 50), "TAX INVOICE", font=f_title, fill=ink)
    d.text((L, 110), bill.seller.name, font=f_b, fill=ink)
    y = 142
    for t in textwrap.wrap(bill.seller.address, 48):
        d.text((L, y), t, font=f, fill=ink)
        y += 28
    d.text((L, y), f"Phone: {bill.seller.phone}", font=f, fill=ink)
    d.text((L, y + 28), f"GSTIN: {bill.seller.gstin}", font=f_b, fill=ink)
    box = (640, 50, R, 200)                            # invoice details box, top right
    d.rectangle(box, outline=grid, width=2)
    d.text((660, 68), f"Invoice No.: {bill.invoice_no}", font=f_b, fill=ink)
    d.text((660, 112), f"Invoice Date: {bill.date.strftime('%d/%m/%Y')}", font=f, fill=ink)
    d.text((660, 152), "Original for recipient", font=f_s, fill=grid)

    y = 270
    d.rectangle((L, y, R, y + 150), outline=grid, width=2)
    d.text((L + 14, y + 10), "Bill to / Buyer", font=f_s, fill=grid)
    d.text((L + 14, y + 38), bill.buyer.name, font=f_b, fill=ink)
    yy = y + 70
    for t in textwrap.wrap(bill.buyer.address, 70)[:2]:
        d.text((L + 14, yy), t, font=f, fill=ink)
        yy += 26
    if bill.buyer.gstin:
        d.text((L + 14, y + 118), f"GSTIN: {bill.buyer.gstin}", font=f, fill=ink)

    # the item table: ruled, with a header row
    cols = [("No", L, 40), ("Description", L + 40, 330), ("Qty", L + 370, 90), ("Unit", L + 460, 80),
            ("Rate", L + 540, 130), ("GST %", L + 670, 100), ("Amount (Rs)", L + 770, 170)]
    y = 470
    d.rectangle((L, y, R, y + 44), fill=(228, 230, 236), outline=grid, width=2)
    for name, x, _ in cols:
        d.text((x + 8, y + 10), name, font=f_b if False else f_s, fill=ink)
    y += 44
    for n, l in enumerate(bill.lines, 1):
        d.rectangle((L, y, R, y + 46), outline=grid, width=1)
        cells = [str(n), l.item_name, fmt_qty(l.qty), l.unit, f"{l.rate:.2f}", f"{l.slab}%", f"{l.taxable:.2f}"]
        for (name, x, w), text in zip(cols, cells):
            tx = x + 8
            if name in ("Rate", "Amount (Rs)"):
                tx = x + w - 10 - f.getlength(text)
            d.text((tx, y + 11), text, font=f, fill=ink)
        y += 46
    for _, x, _ in cols[1:]:                           # column rules down the whole table
        d.line((x, 514, x, y), fill=grid, width=1)

    # totals block, right aligned
    y += 24
    rows = [("Taxable value", bill.taxable_total)]
    rows += [("IGST", bill.igst_total)] if bill.interstate else [("CGST", bill.cgst_total), ("SGST", bill.sgst_total)]
    rows += [("Round off", None)]
    for label, v in rows:
        text = f"{bill.round_off:+.2f}" if v is None else f"{v:.2f}"
        d.text((L + 560, y), label, font=f, fill=ink)
        d.text((R - 20 - f.getlength(text), y), text, font=f, fill=ink)
        y += 34
    d.line((L + 550, y + 2, R, y + 2), fill=ink, width=2)
    text = f"{bill.total:.2f}"
    d.text((L + 560, y + 12), "GRAND TOTAL", font=f_b, fill=ink)
    d.text((R - 20 - f_b.getlength(text), y + 12), text, font=f_b, fill=ink)
    d.text((L, H - 130), "Declaration: we declare that this invoice shows the actual price of the goods described.", font=f_s, fill=grid)
    d.text((L, H - 100), "SYNTHETIC SAMPLE. Fictional shop, not a real invoice.", font=f_s, fill=grid)
    d.text((R - 260, H - 100), "Authorised signatory", font=f_s, fill=grid)

    a = np.asarray(img, dtype=np.float32)
    rs = np.random.RandomState(rng.randrange(2 ** 31))
    a += rs.normal(0, 6, a.shape)                                         # scanner noise
    shadow = np.linspace(rng.uniform(0.80, 0.9), 1.0, 160)                # darker band down the left edge
    a[:, :160] *= shadow[None, :, None]
    a += rs.uniform(-3, 3, (a.shape[0], 1, 1))                            # scan line banding
    img = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.6))
    return img.rotate(rng.uniform(-0.9, 0.9), resample=Image.BICUBIC, expand=True, fillcolor=(214, 214, 214))


RENDERERS = {"thermal": render_thermal, "a4": render_a4}


def main() -> None:
    bills = pick_subset(make_planted_bills())
    for layout, (prefix, ext) in LAYOUTS.items():
        folder = OUT / layout
        folder.mkdir(parents=True, exist_ok=True)
        for old in [*folder.glob("*.png"), *folder.glob("*.jpg")]:
            old.unlink()
        for b in bills:
            rng = random.Random(f"{SEED}-{layout}-{b.bill_id}")
            img = RENDERERS[layout](b, rng)
            img.save(folder / f"{prefix}{b.bill_id}.{ext}", **({"quality": 80} if ext == "jpg" else {}))
        print(f"{layout}: {len(bills)} bills -> {folder.relative_to(OUT.parent.parent)}")
    print("bills:", ", ".join(b.bill_id for b in bills))


if __name__ == "__main__":
    main()
