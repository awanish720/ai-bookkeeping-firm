"""Generate synthetic kirana bills (PNG) plus ground-truth JSON.

Everything here is FICTIONAL: shop names, addresses and GSTINs are generated.
Same SEED -> same output every run.

Built step by step:
  Step 1: GSTIN generation + checksum
  Step 2: fictional shops (client, suppliers, B2B customers)
  Step 3: item catalogue with GST slabs, and which supplier sells what
  Step 4: bill data model, GST arithmetic, 60 clean bills as data
  Step 5: render bills as receipt-style PNGs
  Step 6: plant data errors (wrong total, bad GSTIN, old rate, duplicate); pick image-defect bills
  Step 7: blur/rotate images, write ground-truth JSON + manifest, verify files on disk

Run:  python data/generate_bills.py
"""
import copy
import hashlib
import json
import random
import string
import textwrap
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont

SEED = 2026

# GSTIN uses base-36 digits: 0-9 then A-Z. A character's value is its position here.
GSTIN_CHARS = string.digits + string.ascii_uppercase  # "0123456789ABCDEF...XYZ"

# State codes used in the demo. The first one is the "home" state; the rest
# are used by out-of-state shops so some bills need IGST instead of CGST+SGST.
HOME_STATE = "33"  # Tamil Nadu
OTHER_STATES = {"29": "Karnataka", "32": "Kerala", "37": "Andhra Pradesh"}


# ---------------------------------------------------------------- GSTIN ----

def gstin_check_char(first14: str) -> str:
    """Return the checksum character for the first 14 characters of a GSTIN.

    Standard algorithm:
      - value of each char = its position in GSTIN_CHARS (base 36)
      - multiply by 1 for chars at even positions (0, 2, 4...), by 2 for odd
      - split the product into (quotient, remainder) when divided by 36 and add both
      - check value = (36 - total mod 36) mod 36
    """
    total = 0
    for i, ch in enumerate(first14):
        value = GSTIN_CHARS.index(ch)
        weight = 1 if i % 2 == 0 else 2
        quotient, remainder = divmod(value * weight, 36)
        total += quotient + remainder
    return GSTIN_CHARS[(36 - total % 36) % 36]


def is_valid_gstin(gstin: str) -> bool:
    """True if the format is right and the last char matches the checksum."""
    if len(gstin) != 15 or any(c not in GSTIN_CHARS for c in gstin):
        return False
    return gstin[14] == gstin_check_char(gstin[:14])


def make_gstin(rng: random.Random, state_code: str) -> str:
    """Build a random, checksum-valid, fictional GSTIN for the given state."""
    letters = string.ascii_uppercase
    pan = (
        "".join(rng.choice(letters) for _ in range(3))  # 3 random letters
        + rng.choice("PCFH")                            # 4th letter = holder type
        + rng.choice(letters)                           # 5th letter
        + "".join(rng.choice(string.digits) for _ in range(4))
        + rng.choice(letters)
    )
    entity = rng.choice("123456789")  # which registration of this PAN in the state
    first14 = state_code + pan + entity + "Z"  # 14th char is always 'Z'
    return first14 + gstin_check_char(first14)


def corrupt_gstin(gstin: str, rng: random.Random) -> str:
    """Return the same GSTIN with a WRONG checksum char (for a planted error)."""
    wrong = rng.choice([c for c in GSTIN_CHARS if c != gstin[14]])
    return gstin[:14] + wrong


# ---------------------------------------------------------------- shops ----

@dataclass
class Shop:
    """A fictional business that appears on bills."""
    name: str
    address: str
    state_code: str
    phone: str
    gstin: str          # "" for walk-in customers (B2C), who have no GSTIN
    role: str           # "client", "supplier", or "customer"


# Hand-written (clearly invented) names. Hand-picked lists instead of Faker so we
# never accidentally produce a real person's or business's name.
CLIENT_NAME = "Sri Anjali Provision Stores"
CLIENT_ADDRESS = "14, Temple Street, Example Nagar, Chennai 600099"

# (name, address, state_code) for each supplier. First 5 are in-state; last 3 are not.
SUPPLIERS = [
    ("Kaveri Wholesale Traders", "22, Market Road, Sample Colony, Chennai 600098", "33"),
    ("Poonga Rice & Pulses", "7, Mill Street, Demo Puram, Madurai 625099", "33"),
    ("Vel Oil & Spice Agency", "91, Godown Lane, Test Nagar, Coimbatore 641099", "33"),
    ("Annam Biscuits Distributors", "5, Depot Road, Sample Town, Salem 636099", "33"),
    ("Thendral Soaps & Home Care", "18, Bazaar Cross, Mock Garden, Trichy 620099", "33"),
    ("Malnad Coffee & Snacks Co", "3, Factory Layout, Demo Hosur Road, Bengaluru 560099", "29"),
    ("Backwater Tea & Spices", "41, Harbour Road, Example Beach, Kochi 682099", "32"),
    ("Godavari Cooking Oils", "12, Mill Compound, Test Peta, Vijayawada 520099", "37"),
]

# B2B customers: small businesses in Tamil Nadu that buy from the kirana and give a GSTIN.
B2B_CUSTOMERS = [
    ("Amudham Tiffin Centre", "9, Canteen Lane, Sample Nagar, Chennai 600097"),
    ("Hotel Mullai Residency", "30, Main Road, Demo Colony, Chennai 600096"),
    ("Sakthi Tea Stall", "2, Bus Stand Road, Test Puram, Chennai 600095"),
]


def make_phone(rng: random.Random) -> str:
    """Fictional Chennai-style landline using the '555' convention for fake numbers."""
    return f"044-5550-{rng.randint(1000, 9999)}"


def build_shops(rng: random.Random) -> dict:
    """Create all fictional shops. Returns {"client": Shop, "suppliers": [...],
    "b2b_customers": [...]}.  GSTINs come from make_gstin, so they pass the checksum."""
    client = Shop(CLIENT_NAME, CLIENT_ADDRESS, HOME_STATE, make_phone(rng),
                  make_gstin(rng, HOME_STATE), "client")
    suppliers = [Shop(n, a, s, make_phone(rng), make_gstin(rng, s), "supplier")
                 for n, a, s in SUPPLIERS]
    b2b = [Shop(n, a, HOME_STATE, make_phone(rng), make_gstin(rng, HOME_STATE), "customer")
           for n, a in B2B_CUSTOMERS]
    return {"client": client, "suppliers": suppliers, "b2b_customers": b2b}


# ------------------------------------------------------------- catalogue ----

# The only slabs that exist since 22 Sep 2025. 12 and 28 are deliberately absent:
# they only appear on bills through the planted "old rate" error.
VALID_SLABS = (0, 5, 18, 40)


@dataclass(frozen=True)
class Item:
    """One product a kirana buys or sells."""
    name: str
    unit: str            # how quantity is counted: "kg", "L", "pack", "bottle"...
    category: str        # decides which suppliers sell it
    price_min: int       # base price per unit in rupees, BEFORE GST
    price_max: int
    slab: int            # GST rate in percent


# Slab notes: every slab below was checked on 2026-11-27 against the "Consolidated GST Rate
# Chart of Goods, w.e.f. 22.09.2025, as amended up to 31.03.2026" (a state compilation of
# CBIC Notification 9/2025 and 10/2025-Central Tax (Rate)). Dishwash liquid and floor
# cleaner are not named there; they fall under HSN 3402 (cleaning preparations) at 18%.
# One correction came out of the check: chocolate (HSN 1806) is 5%, not 18%.
CATALOGUE = [
    # --- staples (packaged, labelled) ---
    Item("Ponni Rice", "kg", "staples", 48, 56, 5),          # confirmed (rate chart)
    Item("Toor Dal", "kg", "staples", 120, 140, 5),          # confirmed (rate chart)
    Item("Moong Dal", "kg", "staples", 100, 120, 5),         # confirmed (rate chart)
    Item("Wheat Atta", "kg", "staples", 36, 44, 5),          # confirmed (rate chart)
    Item("Sugar", "kg", "staples", 40, 46, 5),               # confirmed
    Item("Iodised Salt 1kg", "pack", "staples", 18, 24, 0),  # confirmed (rate chart)
    # --- oils and spices ---
    Item("Sunflower Oil 1L", "pouch", "oils_spices", 120, 145, 5),    # confirmed
    Item("Groundnut Oil 1L", "pouch", "oils_spices", 170, 200, 5),    # confirmed
    Item("Turmeric Powder 100g", "pack", "oils_spices", 25, 35, 5),   # confirmed (rate chart)
    Item("Red Chilli Powder 100g", "pack", "oils_spices", 30, 45, 5), # confirmed (rate chart)
    # --- dairy ---
    Item("UHT Milk 1L", "pack", "dairy", 62, 70, 0),         # confirmed
    Item("Paneer 200g", "pack", "dairy", 70, 85, 0),         # confirmed (pre-packed)
    Item("Ghee 500ml", "jar", "dairy", 280, 330, 5),         # confirmed
    Item("Butter 100g", "pack", "dairy", 52, 58, 5),         # confirmed
    # --- biscuits and snacks ---
    Item("Glucose Biscuits 150g", "pack", "snacks", 8, 10, 5),   # confirmed
    Item("Cream Biscuits 100g", "pack", "snacks", 8, 12, 5),     # confirmed
    Item("Mixture Namkeen 200g", "pack", "snacks", 40, 55, 5),   # confirmed
    Item("Chocolate Bar 40g", "pack", "snacks", 25, 35, 5),      # corrected from 18 (HSN 1806 is 5%)
    # --- tea and coffee ---
    Item("Tea Powder 250g", "pack", "hot_drinks", 90, 120, 5),         # confirmed (rate chart)
    Item("Filter Coffee Powder 200g", "pack", "hot_drinks", 110, 150, 5),  # confirmed (rate chart)
    # --- personal care ---
    Item("Toilet Soap 100g", "pack", "personal_care", 28, 38, 5),   # confirmed
    Item("Toothpaste 150g", "pack", "personal_care", 70, 95, 5),    # confirmed
    Item("Shampoo 180ml", "bottle", "personal_care", 85, 120, 5),   # confirmed
    # --- home care ---
    Item("Detergent Powder 1kg", "pack", "home_care", 90, 120, 18),  # confirmed (rate chart)
    Item("Dishwash Liquid 500ml", "bottle", "home_care", 85, 110, 18),  # confirmed (rate chart)
    Item("Floor Cleaner 1L", "bottle", "home_care", 100, 130, 18),   # confirmed (rate chart)
    # --- cold drinks (40% slab) ---
    Item("Cola Soft Drink 750ml", "bottle", "cold_drinks", 30, 40, 40),      # confirmed
    Item("Orange Aerated Drink 600ml", "bottle", "cold_drinks", 25, 35, 40), # confirmed
]

# 4-digit HSN heading of each item, used only to look the item up in the official rate chart
# (tools/verify_rates.py). Headings were read from the same consolidated chart as the slabs.
ITEM_HSN = {
    "Ponni Rice": "1006", "Toor Dal": "0713", "Moong Dal": "0713", "Wheat Atta": "1101",
    "Sugar": "1701", "Iodised Salt 1kg": "2501", "Sunflower Oil 1L": "1512", "Groundnut Oil 1L": "1508",
    "Turmeric Powder 100g": "0910", "Red Chilli Powder 100g": "0904", "UHT Milk 1L": "0401",
    "Paneer 200g": "0406", "Ghee 500ml": "0405", "Butter 100g": "0405", "Glucose Biscuits 150g": "1905",
    "Cream Biscuits 100g": "1905", "Mixture Namkeen 200g": "2106", "Chocolate Bar 40g": "1806",
    "Tea Powder 250g": "0902", "Filter Coffee Powder 200g": "0901", "Toilet Soap 100g": "3401",
    "Toothpaste 150g": "3306", "Shampoo 180ml": "3305", "Detergent Powder 1kg": "3402",
    "Dishwash Liquid 500ml": "3402", "Floor Cleaner 1L": "3402", "Cola Soft Drink 750ml": "2202",
    "Orange Aerated Drink 600ml": "2202",
}

# Which categories each supplier sells (keyed by supplier name from SUPPLIERS).
SUPPLIER_CATEGORIES = {
    "Kaveri Wholesale Traders": ["dairy", "snacks", "personal_care"],
    "Poonga Rice & Pulses": ["staples"],
    "Vel Oil & Spice Agency": ["oils_spices"],
    "Annam Biscuits Distributors": ["snacks", "cold_drinks"],
    "Thendral Soaps & Home Care": ["personal_care", "home_care"],
    "Malnad Coffee & Snacks Co": ["hot_drinks", "snacks"],
    "Backwater Tea & Spices": ["hot_drinks", "oils_spices"],
    "Godavari Cooking Oils": ["oils_spices"],
}


def items_for_supplier(supplier: Shop) -> list:
    """All catalogue items this supplier can sell."""
    cats = SUPPLIER_CATEGORIES[supplier.name]
    return [item for item in CATALOGUE if item.category in cats]


# ---------------------------------------------------------------- bills ----

PENNY = Decimal("0.01")
MONTH_YEAR, MONTH_NUM = 2026, 11     # November 2026
N_PURCHASES, N_SALES = 40, 20
SALES_TO_PURCHASES = Decimal("1.3")   # a trader marks up ~30%: sales are ~1.3x purchases


def money(x: Decimal) -> Decimal:
    """Round to paise, halves go up (the usual way invoices are rounded)."""
    return x.quantize(PENNY, rounding=ROUND_HALF_UP)


@dataclass
class Line:
    """One row on a bill. All tax is computed on `taxable` (qty x rate)."""
    item_name: str
    unit: str
    qty: Decimal
    rate: Decimal        # price per unit before GST
    slab: int            # GST percent
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal


@dataclass
class Bill:
    bill_id: str
    kind: str            # "purchase" (client buys) or "sale" (client sells)
    invoice_no: str
    date: date
    seller: Shop
    buyer: Shop
    lines: list
    taxable_total: Decimal = Decimal("0")
    cgst_total: Decimal = Decimal("0")
    sgst_total: Decimal = Decimal("0")
    igst_total: Decimal = Decimal("0")
    round_off: Decimal = Decimal("0")
    total: Decimal = Decimal("0")
    # None for a clean bill. Otherwise {"type": ..., plus the CORRECT values}.
    # The fields above always hold what is PRINTED on the bill, even when wrong.
    error: Optional[dict] = None

    @property
    def interstate(self) -> bool:
        """Different state on seller and buyer -> IGST, otherwise CGST + SGST."""
        return self.seller.state_code != self.buyer.state_code


def make_line(item: Item, qty: Decimal, rate: Decimal, interstate: bool) -> Line:
    """Build one line and compute its tax."""
    taxable = money(qty * rate)
    if interstate:
        igst = money(taxable * item.slab / 100)
        cgst = sgst = Decimal("0.00")
    else:
        # Each half is the taxable value x (slab/2)%, rounded on its own,
        # so CGST always equals SGST exactly.
        cgst = sgst = money(taxable * Decimal(item.slab) / 200)
        igst = Decimal("0.00")
    return Line(item.name, item.unit, qty, rate, item.slab, taxable, cgst, sgst, igst)


def compute_totals(bill: Bill) -> None:
    """Fill in the bill totals from its lines. The grand total is rounded to the
    nearest whole rupee, and `round_off` records the difference (shown on bills)."""
    bill.taxable_total = sum((l.taxable for l in bill.lines), Decimal("0"))
    bill.cgst_total = sum((l.cgst for l in bill.lines), Decimal("0"))
    bill.sgst_total = sum((l.sgst for l in bill.lines), Decimal("0"))
    bill.igst_total = sum((l.igst for l in bill.lines), Decimal("0"))
    exact = bill.taxable_total + bill.cgst_total + bill.sgst_total + bill.igst_total
    rounded = exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    bill.round_off = rounded - exact
    bill.total = rounded


def pick_quantity(rng: random.Random, item: Item, bulk: bool) -> Decimal:
    """Purchases are bulk. Sales start small here and are scaled up later so that total
    sales come out at SALES_TO_PURCHASES x total purchases (see generate_clean_bills)."""
    if item.unit == "kg":
        # kg sales go in half-kilo steps; wholesale is whole kilos.
        return Decimal(rng.randint(5, 25)) if bulk else Decimal(rng.randint(1, 10)) / 2
    return Decimal(rng.randint(6, 24)) if bulk else Decimal(rng.randint(1, 6))


def scale_quantity(item: Item, qty: Decimal, k: Decimal) -> Decimal:
    """qty x k, kept realistic: whole units, or half-kilos for kg items, never below one step."""
    scaled = qty * k
    if item.unit == "kg":
        return max(Decimal("0.5"), (scaled * 2).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / 2)
    return max(Decimal("1"), scaled.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def pick_rate(rng: random.Random, item: Item, retail: bool) -> Decimal:
    """Random price within the item's range, in paise. Retail adds 10-25% markup."""
    paise = rng.randint(item.price_min * 100, item.price_max * 100)
    if retail:
        paise = paise * rng.randint(110, 125) // 100
    return Decimal(paise) / 100


def invoice_prefix(name: str) -> str:
    """Up to 3 capital letters from a shop name: 'Kaveri Wholesale Traders' -> 'KWT'."""
    return "".join(w[0] for w in name.split() if w[0].isalpha())[:3].upper()


def generate_clean_bills(rng: random.Random, shops: dict) -> list:
    """Make N_PURCHASES + N_SALES correct bills for the month, sorted by date."""
    client = shops["client"]
    suppliers = shops["suppliers"]
    # In-state suppliers get weight 2, out-of-state weight 1: about 3 in 13 bills are IGST.
    weights = [2 if s.state_code == HOME_STATE else 1 for s in suppliers]
    walk_in = Shop("Walk-in Customer", "", HOME_STATE, "", "", "customer")

    drafts = []  # (date, kind, seller, buyer, lines)
    for _ in range(N_PURCHASES):
        supplier = rng.choices(suppliers, weights)[0]
        pool = items_for_supplier(supplier)
        chosen = rng.sample(pool, rng.randint(2, min(6, len(pool))))
        d = date(MONTH_YEAR, MONTH_NUM, rng.randint(1, 30))
        interstate = supplier.state_code != client.state_code
        lines = [make_line(i, pick_quantity(rng, i, True), pick_rate(rng, i, False), interstate)
                 for i in chosen]
        drafts.append((d, "purchase", supplier, client, lines))
    # Sales are planned first (items, small base quantities, rates). Then one scale factor is
    # chosen so total sales taxable value is about SALES_TO_PURCHASES x total purchases.
    purchases_taxable = sum((l.taxable for d in drafts for l in d[4]), Decimal("0"))
    plans = []   # (date, buyer, [(item, base_qty, rate)])
    for _ in range(N_SALES):
        # About one sale in three goes to a B2B customer with a GSTIN, the rest are walk-ins.
        buyer = rng.choice(shops["b2b_customers"]) if rng.random() < 1 / 3 else walk_in
        chosen = rng.sample(CATALOGUE, rng.randint(2, 6))
        d = date(MONTH_YEAR, MONTH_NUM, rng.randint(1, 30))
        plans.append((d, buyer, [(i, pick_quantity(rng, i, False), pick_rate(rng, i, True)) for i in chosen]))

    target = purchases_taxable * SALES_TO_PURCHASES
    k = Decimal("1")
    for _ in range(4):   # rounding quantities moves the total a little, so nudge k a few times
        total = sum((money(scale_quantity(i, q, k) * r) for _, _, ls in plans for i, q, r in ls), Decimal("0"))
        k = k * target / total
    for d, buyer, ls in plans:
        interstate = client.state_code != buyer.state_code
        lines = [make_line(i, scale_quantity(i, q, k), r, interstate) for i, q, r in ls]
        drafts.append((d, "sale", client, buyer, lines))

    drafts.sort(key=lambda x: x[0])  # stable sort: same-day bills keep creation order

    # Invoice numbers count up per seller, starting from a random offset.
    counters = {}
    bills = []
    for n, (d, kind, seller, buyer, lines) in enumerate(drafts, start=1):
        if seller.gstin not in counters:
            counters[seller.gstin] = rng.randint(100, 900)
        counters[seller.gstin] += 1
        bill = Bill(f"B{n:03d}", kind, f"{invoice_prefix(seller.name)}/{counters[seller.gstin]:04d}",
                    d, seller, buyer, lines)
        compute_totals(bill)
        bills.append(bill)
    return bills


# -------------------------------------------------------------- render ----

BILLS_DIR = Path(__file__).parent / "bills"   # gitignored; recreated on every run
CHARS = 46                                     # receipt width in characters
FONT_SIZE = 20
MARGIN = 30
INK = (25, 25, 25)
PAPER = (250, 248, 240)

# Candidate font files, first one found wins. Monospace so columns line up.
REGULAR_FONTS = ["/System/Library/Fonts/Supplemental/Courier New.ttf",
                 "/Library/Fonts/Courier New.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"]
BOLD_FONTS = ["/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
              "/Library/Fonts/Courier New Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"]


def load_font(candidates: list) -> ImageFont.FreeTypeFont:
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, FONT_SIZE)
    return ImageFont.load_default(FONT_SIZE)   # last resort: Pillow's built-in font


def fmt_qty(q: Decimal) -> str:
    """13 -> '13', 0.5 -> '0.5' (no exponent, no trailing zeros)."""
    return f"{q.normalize():f}"


def two_col(left: str, right: str) -> str:
    """Left text and right text on one receipt line, padded with spaces between."""
    return left + " " * max(1, CHARS - len(left) - len(right)) + right


def bill_to_lines(bill: Bill) -> list:
    """Turn a bill into [(text, is_bold), ...] receipt lines. Text only, no drawing."""
    rule = "-" * CHARS
    out = [("TAX INVOICE".center(CHARS), True), (bill.seller.name.center(CHARS), True)]
    for part in textwrap.wrap(bill.seller.address, CHARS):
        out.append((part.center(CHARS), False))
    out.append((f"Ph: {bill.seller.phone}".center(CHARS), False))
    out.append((f"GSTIN: {bill.seller.gstin}".center(CHARS), False))
    out += [(rule, False),
            (two_col(f"Invoice: {bill.invoice_no}", f"Date: {bill.date.strftime('%d-%m-%Y')}"), False),
            (rule, False), ("Bill to:", False), (bill.buyer.name, True)]
    for part in textwrap.wrap(bill.buyer.address, CHARS):
        out.append((part, False))
    if bill.buyer.gstin:                      # walk-in customers have no GSTIN
        out.append((f"GSTIN: {bill.buyer.gstin}", False))
    out += [(rule, False), (two_col("Item", "Amount   GST"), True), (rule, False)]
    for l in bill.lines:
        out.append((l.item_name, False))
        out.append((two_col(f"  {fmt_qty(l.qty)} {l.unit} x {l.rate:.2f}",
                            f"{l.taxable:>10.2f} {l.slab:>3}%"), False))
    out.append((rule, False))
    out.append((two_col("Taxable value", f"{bill.taxable_total:.2f}"), False))
    if bill.interstate:
        out.append((two_col("IGST", f"{bill.igst_total:.2f}"), False))
    else:
        out.append((two_col("CGST", f"{bill.cgst_total:.2f}"), False))
        out.append((two_col("SGST", f"{bill.sgst_total:.2f}"), False))
    out.append((two_col("Round off", f"{bill.round_off:+.2f}"), False))
    out += [(rule, False), (two_col("TOTAL Rs.", f"{bill.total:.2f}"), True), (rule, False),
            ("Thank you, visit again".center(CHARS), False),
            ("*** SAMPLE - SYNTHETIC BILL ***".center(CHARS), True),
            ("Fictional shop. Not a real invoice.".center(CHARS), False)]
    return out


def render_bill(bill: Bill) -> Image.Image:
    """Draw the bill as an image that looks like a printed receipt."""
    regular, bold = load_font(REGULAR_FONTS), load_font(BOLD_FONTS)
    lines = bill_to_lines(bill)
    char_w = regular.getlength("M")            # monospace: every character is this wide
    line_h = int(FONT_SIZE * 1.4)
    width = int(CHARS * char_w) + 2 * MARGIN
    height = len(lines) * line_h + 2 * MARGIN
    img = Image.new("RGB", (width, height), PAPER)
    draw = ImageDraw.Draw(img)
    draw.rectangle([4, 4, width - 5, height - 5], outline=(190, 185, 170), width=2)
    y = MARGIN
    for text, is_bold in lines:
        draw.text((MARGIN, y), text, font=bold if is_bold else regular, fill=INK)
        y += line_h
    return img


def apply_image_defect(img: Image.Image, bill: Bill) -> Image.Image:
    """Damage the picture for 'blurry' / 'rotated' bills; other bills pass through."""
    kind = bill.error["type"] if bill.error else None
    if kind == "blurry":
        return img.filter(ImageFilter.GaussianBlur(bill.error["blur_radius"]))
    if kind == "rotated":
        # expand=True grows the canvas so no corner is cut off; the grey fill looks
        # like the table the bill was photographed on.
        return img.rotate(bill.error["angle"], resample=Image.BICUBIC,
                          expand=True, fillcolor=(205, 205, 205))
    return img


# ---------------------------------------------------------- write files ----

TRUTH_DIR = Path(__file__).parent / "truth"   # committed to git: the evals need it


def correct_tax(bill: Bill) -> dict:
    """Tax per head recomputed from the line items at the CORRECT slabs. Only the
    old_rate error changes a slab; every other bill's printed lines are right."""
    fixed = {}
    if bill.error and bill.error["type"] == "old_rate":
        fixed[bill.error["line_index"]] = bill.error["correct_slab"]
    cgst = sgst = igst = taxable = Decimal("0")
    for n, l in enumerate(bill.lines):
        item = next(i for i in CATALOGUE if i.name == l.item_name)
        line = make_line(replace(item, slab=fixed.get(n, l.slab)), l.qty, l.rate, bill.interstate)
        taxable, cgst, sgst, igst = taxable + line.taxable, cgst + line.cgst, sgst + line.sgst, igst + line.igst
    return {"taxable": taxable, "cgst": cgst, "sgst": sgst, "igst": igst}


def expected_for(bill: Bill) -> dict:
    """What the agent's draft SHOULD do with this bill BEFORE the accountant acts
    (the rule in SPEC.md, 'Expected GST payable').
      treatment: output (sale tax) | input (purchase credit) | input_on_hold | excluded
      flag:      required (must be in the review queue) | optional | none"""
    kind = bill.error["type"] if bill.error else None
    side = "output" if bill.kind == "sale" else "input"
    treatment, flag, reason = side, "none", "clean bill, counted normally"
    if kind == "duplicate":
        treatment, flag, reason = "excluded", "required", f"duplicate of {bill.error['duplicate_of']}, counts once"
    elif kind == "invalid_gstin":
        treatment, flag, reason = "input_on_hold", "required", "supplier GSTIN invalid: no input credit, held for review"
    elif kind == "old_rate":
        if bill.kind == "purchase":
            treatment = "input_on_hold"
        flag, reason = "required", "old 12%/28% rate charged; amounts use the correct slab"
    elif kind == "wrong_total":
        flag, reason = "required", "printed total wrong; amounts use the correct line items"
    elif kind in ("blurry", "rotated"):
        flag, reason = "optional", "image damaged; correct extraction or a review flag both pass"
    t = correct_tax(bill)
    return {"treatment": treatment, "flag": flag, "reason": reason,
            "correct_taxable": f"{t['taxable']:.2f}",
            "correct_tax": {h: f"{t[h]:.2f}" for h in ("cgst", "sgst", "igst")}}


def utilise_credit(output: dict, credit: dict) -> tuple:
    """Set input credit against output tax in the order the GST rules require:
    IGST credit first against IGST, then CGST, then SGST; CGST credit against CGST, then
    IGST; SGST credit against SGST, then IGST (never CGST against SGST or the reverse).
    Returns (cash payable per head, unused credit per head). Written separately from
    agent/gst.py on purpose, so the two can be checked against each other."""
    out, cr = dict(output), dict(credit)
    for credit_head, targets in (("igst", ("igst", "cgst", "sgst")), ("cgst", ("cgst", "igst")),
                                 ("sgst", ("sgst", "igst"))):
        for target in targets:
            used = min(cr[credit_head], out[target])
            cr[credit_head] -= used
            out[target] -= used
    return out, cr


def expected_draft(bills: list) -> dict:
    """Expected monthly figures per tax head, summed from each bill's `expected` block."""
    heads = ("cgst", "sgst", "igst")
    total = {k: {h: Decimal("0") for h in heads} for k in ("output", "input", "input_on_hold")}
    for b in bills:
        e = expected_for(b)
        if e["treatment"] in total:
            for h in heads:
                total[e["treatment"]][h] += Decimal(e["correct_tax"][h])
    payable, carry = utilise_credit(total["output"], total["input"])
    with_hold = {h: total["input"][h] + total["input_on_hold"][h] for h in heads}
    payable_if_approved, _ = utilise_credit(total["output"], with_hold)
    fmt = lambda d: {h: f"{v:.2f}" for h, v in d.items()}
    return {"output_tax": fmt(total["output"]), "itc_eligible": fmt(total["input"]),
            "itc_on_hold": fmt(total["input_on_hold"]), "net_payable": fmt(payable),
            "credit_carried_forward": fmt(carry), "net_if_held_credit_approved": fmt(payable_if_approved),
            "note": "net_payable = cash payable per head after setting credit against tax in the legal "
                    "order (IGST credit first); credit_carried_forward = credit left over"}


def bill_to_truth(bill: Bill) -> dict:
    """Ground truth for one bill. Values are what is PRINTED (so extraction can be
    scored against them); `planted_error` holds what is CORRECT. Money is a string
    with exactly 2 decimals, so no float rounding can creep in."""
    m = lambda x: f"{x:.2f}"
    return {
        "bill_id": bill.bill_id,
        "image": f"{bill.bill_id}.png",
        "kind": bill.kind,
        "invoice_no": bill.invoice_no,
        "date": bill.date.isoformat(),
        "seller": asdict(bill.seller),
        "buyer": asdict(bill.buyer),
        "interstate": bill.interstate,
        "lines": [{"item_name": l.item_name, "unit": l.unit, "qty": fmt_qty(l.qty),
                   "rate": m(l.rate), "gst_rate": l.slab, "taxable": m(l.taxable),
                   "cgst": m(l.cgst), "sgst": m(l.sgst), "igst": m(l.igst)}
                  for l in bill.lines],
        "totals": {"taxable": m(bill.taxable_total), "cgst": m(bill.cgst_total),
                   "sgst": m(bill.sgst_total), "igst": m(bill.igst_total),
                   "round_off": f"{bill.round_off:+.2f}", "total": m(bill.total)},
        "planted_error": bill.error,
        "expected": expected_for(bill),
    }


def write_rate_table() -> None:
    """data/gst_rates.json: the slab table the agent consults (current/retired slabs plus the
    correct slab per item). Items come from CATALOGUE, whose slabs were checked against the
    consolidated rate chart. A test keeps this file and CATALOGUE in sync."""
    table = {
        "effective_from": "2025-09-22",
        "current_slabs": list(VALID_SLABS),
        "retired_slabs": [12, 28],
        "source": "Consolidated GST Rate Chart of Goods, w.e.f. 22.09.2025 (CBIC Notification "
                  "9/2025-Central Tax (Rate)). Local copy: no live fetch (Olostep skipped for time).",
        "items": {i.name: {"slab": i.slab, "hsn": ITEM_HSN[i.name]} for i in CATALOGUE},
    }
    # Keep the extra items added by tools/add_rate_items.py: regenerating the bills must not shrink the table.
    path = Path(__file__).parent / "gst_rates.json"
    if path.exists():
        previous = json.loads(path.read_text(encoding="utf-8"))
        table["items"].update({k: v for k, v in previous.get("items", {}).items() if k not in table["items"]})
    path.write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")


def write_dataset(bills: list) -> None:
    """Write one PNG and one truth JSON per bill, plus a manifest. Old files are
    removed first so a changed plan can never leave stale files behind."""
    BILLS_DIR.mkdir(exist_ok=True)
    TRUTH_DIR.mkdir(exist_ok=True)
    for old in [*BILLS_DIR.glob("B*.png"), *TRUTH_DIR.glob("B*.json")]:
        old.unlink()
    for b in bills:
        apply_image_defect(render_bill(b), b).save(BILLS_DIR / f"{b.bill_id}.png")
        text = json.dumps(bill_to_truth(b), indent=2, ensure_ascii=False)
        (TRUTH_DIR / f"{b.bill_id}.json").write_text(text + "\n", encoding="utf-8")
    client = next(b.buyer for b in bills if b.kind == "purchase")   # the shop we keep books for
    manifest = {"seed": SEED, "month": f"{MONTH_YEAR}-{MONTH_NUM:02d}", "bills": len(bills),
                "client": client.name, "client_gstin": client.gstin,
                "planted_error_counts": ERROR_PLAN, "expected_draft": expected_draft(bills)}
    (TRUTH_DIR / "_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    write_rate_table()
    # The client profile is an INPUT to the agent (who are we keeping books for), not truth.
    profile = {"name": client.name, "gstin": client.gstin, "state_code": client.state_code}
    (Path(__file__).parent / "client.json").write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")


def verify_dataset() -> None:
    """Read the files back from disk and check them. Prints a fingerprint: run the
    generator twice, and the fingerprint must be identical."""
    pngs = sorted(BILLS_DIR.glob("B*.png"))
    jsons = sorted(TRUTH_DIR.glob("B*.json"))
    assert len(pngs) == len(jsons) == N_PURCHASES + N_SALES, (len(pngs), len(jsons))
    errors = {}
    sizes = {}
    for p in jsons:
        truth = json.loads(p.read_text(encoding="utf-8"))
        assert p.stem == truth["bill_id"] and (BILLS_DIR / truth["image"]).exists()
        if truth["planted_error"]:
            errors.setdefault(truth["planted_error"]["type"], []).append(truth["bill_id"])
        with Image.open(BILLS_DIR / truth["image"]) as im:
            sizes[truth["bill_id"]] = im.size
    assert {t: len(v) for t, v in errors.items()} == ERROR_PLAN
    # A rotated image is wider than the same bill would be unrotated (canvas grew).
    for bid in errors["rotated"]:
        assert sizes[bid][0] > 612, f"{bid} does not look rotated: {sizes[bid]}"
    digest = hashlib.sha256()
    for p in [*pngs, *jsons]:
        digest.update(p.read_bytes())
    print(f"\nWrote {len(pngs)} PNGs to {BILLS_DIR}")
    print(f"Wrote {len(jsons)} truth files to {TRUTH_DIR} (+ _manifest.json)")
    manifest = json.loads((TRUTH_DIR / "_manifest.json").read_text(encoding="utf-8"))
    d = manifest["expected_draft"]
    print("Expected draft (before the accountant acts):")
    for key in ("output_tax", "itc_eligible", "itc_on_hold", "net_payable", "credit_carried_forward"):
        print(f"  {key:22} CGST {d[key]['cgst']:>10}  SGST {d[key]['sgst']:>10}  IGST {d[key]['igst']:>10}")
    print(f"Dataset fingerprint: {digest.hexdigest()[:16]}  (same on every run)")
    print("PASS: files on disk match the plan")


# --------------------------------------------------------------- plant ----

# How many bills get each error. Total = 15 of 60. The rest stay clean, which is
# what lets the evals measure false flags.
ERROR_PLAN = {"duplicate": 2, "invalid_gstin": 3, "old_rate": 3,
              "wrong_total": 3, "blurry": 2, "rotated": 2}


def plant_errors(rng: random.Random, clean_bills: list) -> list:
    """Return a copy of the bills with ERROR_PLAN errors planted (one per bill)."""
    bills = copy.deepcopy(clean_bills)
    order = list(range(len(bills)))
    rng.shuffle(order)            # seeded shuffle: random-looking but repeatable
    used = set()                  # indexes that already have an error or are reserved

    def take(wanted) -> int:
        """First unused bill (in shuffled order) that satisfies `wanted`."""
        for i in order:
            if i not in used and wanted(bills[i]):
                used.add(i)
                return i
        raise RuntimeError("not enough eligible bills for the error plan")

    is_purchase = lambda b: b.kind == "purchase"

    # 1. Duplicates first, while the originals are still clean. The earlier bill is
    #    the original (kept clean, reserved); the later one is overwritten by a copy.
    for _ in range(ERROR_PLAN["duplicate"]):
        original, dup = sorted((take(is_purchase), take(is_purchase)))
        copy_of = copy.deepcopy(bills[original])
        copy_of.bill_id = bills[dup].bill_id
        copy_of.error = {"type": "duplicate", "duplicate_of": bills[original].bill_id}
        bills[dup] = copy_of

    # 2. Invalid GSTIN: the supplier's checksum character is wrong (typo or fake supplier).
    for _ in range(ERROR_PLAN["invalid_gstin"]):
        b = bills[take(is_purchase)]
        good = b.seller.gstin
        b.seller = replace(b.seller, gstin=corrupt_gstin(good, rng))
        b.error = {"type": "invalid_gstin", "printed_gstin": b.seller.gstin, "correct_gstin": good}

    # 3. Old rate: one line is taxed at a slab that no longer exists. Totals are
    #    recomputed, so the bill adds up correctly; ONLY the rate is wrong.
    has_old_rate_candidate = lambda b: any(l.slab in (5, 40) for l in b.lines)
    for n in range(ERROR_PLAN["old_rate"]):
        # The first one lands on a purchase (so its credit is held); the rest can be anything.
        b = bills[take(lambda b: has_old_rate_candidate(b) and (n > 0 or b.kind == "purchase"))]
        idx = rng.choice([n for n, l in enumerate(b.lines) if l.slab in (5, 40)])
        line = b.lines[idx]
        old_slab = 12 if line.slab == 5 else 28        # 5% was 12% before; 40% was 28%
        item = next(i for i in CATALOGUE if i.name == line.item_name)
        correct_total = b.total
        b.lines[idx] = make_line(replace(item, slab=old_slab), line.qty, line.rate, b.interstate)
        compute_totals(b)
        b.error = {"type": "old_rate", "line_index": idx, "item": line.item_name,
                   "printed_slab": old_slab, "correct_slab": line.slab,
                   "correct_total": f"{correct_total:.2f}"}

    # 4. Wrong total: the printed grand total is off by Rs 10 to Rs 500; lines stay correct.
    for _ in range(ERROR_PLAN["wrong_total"]):
        b = bills[take(lambda b: True)]
        correct = b.total
        b.total = correct + rng.choice([-1, 1]) * rng.choice([10, 20, 50, 100, 200, 500])
        b.error = {"type": "wrong_total", "printed_total": f"{b.total:.2f}",
                   "correct_total": f"{correct:.2f}"}

    # 5. Image defects: the data stays correct; apply_image_defect damages the picture.
    #    The settings are drawn here and stored, so the truth file says what was done.
    #    (These are the last random draws, so earlier choices never change.)
    for _ in range(ERROR_PLAN["blurry"]):
        bills[take(lambda b: True)].error = {"type": "blurry", "blur_radius": rng.choice([2.0, 2.5, 3.0])}
    for _ in range(ERROR_PLAN["rotated"]):
        angle = rng.choice([-1, 1]) * rng.randint(7, 15)      # degrees, counter-clockwise
        bills[take(lambda b: True)].error = {"type": "rotated", "angle": angle}
    return bills


def make_planted_bills() -> list:
    """The whole pipeline so far, from the seed: shops -> clean bills -> planted errors.
    The order of random calls matters; keep it the same everywhere."""
    rng = random.Random(SEED)
    shops = build_shops(rng)
    return plant_errors(rng, generate_clean_bills(rng, shops))


def print_plan(bills: list) -> None:
    planted = [b for b in bills if b.error]
    print(f"\nPlanted errors: {len(planted)} of {len(bills)} bills")
    for b in planted:
        e = b.error
        detail = {"duplicate": f"copy of {e.get('duplicate_of')}",
                  "invalid_gstin": f"{e.get('printed_gstin')} (should be {e.get('correct_gstin')})",
                  "old_rate": f"{e.get('item')} at {e.get('printed_slab')}% (should be {e.get('correct_slab')}%)",
                  "wrong_total": f"printed {e.get('printed_total')}, correct {e.get('correct_total')}",
                  "blurry": f"Gaussian blur, radius {e.get('blur_radius')}",
                  "rotated": f"rotated {e.get('angle')} degrees",
                  }[e["type"]]
        print(f"  {b.bill_id} {b.kind:8} {b.invoice_no:9} {e['type']:14} {detail}")


# ----------------------------------------------------------- self-check ----

def _check_planted() -> None:
    """Re-test every bill with checks written separately from the planting code."""
    bills = make_planted_bills()
    assert len(bills) == N_PURCHASES + N_SALES
    assert bills == make_planted_bills(), "same seed must give identical planted bills"

    def sums_ok(b):  return b.total == b.taxable_total + b.cgst_total + b.sgst_total + b.igst_total + b.round_off
    def gstin_ok(b): return is_valid_gstin(b.seller.gstin)
    def slabs_ok(b): return all(l.slab in VALID_SLABS for l in b.lines)
    seen = {}
    for b in bills:
        key = (b.seller.gstin, b.invoice_no, b.date, b.total)
        kind = b.error["type"] if b.error else None
        if kind == "wrong_total":
            assert not sums_ok(b) and gstin_ok(b) and slabs_ok(b), b.bill_id
        elif kind == "invalid_gstin":
            assert not gstin_ok(b) and sums_ok(b) and slabs_ok(b), b.bill_id
        elif kind == "old_rate":
            assert not slabs_ok(b) and sums_ok(b) and gstin_ok(b), b.bill_id
        elif kind == "duplicate":
            assert key in seen, f"{b.bill_id} claims to be a duplicate but nothing matches"
        else:  # clean bills and image-defect bills must pass every data check
            assert sums_ok(b) and gstin_ok(b) and slabs_ok(b), b.bill_id
            assert key not in seen, f"unplanted duplicate: {b.bill_id}"
        seen[key] = b.bill_id
    counts = {t: sum(1 for b in bills if b.error and b.error["type"] == t) for t in ERROR_PLAN}
    assert counts == ERROR_PLAN, counts
    print_plan(bills)
    print(f"\nPASS: {counts} - each detectable, no clean bill trips a check")


def _check_bills() -> None:
    def make():
        rng = random.Random(SEED)
        shops = build_shops(rng)          # same order as the real run: shops first, then bills
        return generate_clean_bills(rng, shops)

    bills = make()
    assert bills == make(), "same seed must give identical bills"
    assert sum(b.kind == "purchase" for b in bills) == N_PURCHASES
    assert sum(b.kind == "sale" for b in bills) == N_SALES
    for b in bills:
        assert (b.date.year, b.date.month) == (MONTH_YEAR, MONTH_NUM)
        assert is_valid_gstin(b.seller.gstin)
        tax = b.cgst_total + b.sgst_total + b.igst_total
        assert b.total == b.taxable_total + tax + b.round_off, b.bill_id
        assert abs(b.round_off) <= Decimal("0.50"), b.bill_id
        assert b.cgst_total == b.sgst_total, b.bill_id
        if b.interstate:
            assert b.igst_total > 0 or b.taxable_total == 0
            assert b.cgst_total == 0 and b.sgst_total == 0, b.bill_id
        else:
            assert b.igst_total == 0, b.bill_id
        assert all(l.slab in VALID_SLABS for l in b.lines)
    ratio = (sum(b.taxable_total for b in bills if b.kind == "sale")
             / sum(b.taxable_total for b in bills if b.kind == "purchase"))
    assert Decimal("1.25") <= ratio <= Decimal("1.35"), f"sales/purchases ratio {ratio:.3f}"
    n_igst = sum(b.interstate for b in bills)
    n_b2b = sum(b.kind == "sale" and b.buyer.gstin != "" for b in bills)
    print(f"\nBills: {len(bills)} ({N_PURCHASES} purchases, {N_SALES} sales); "
          f"{n_igst} interstate (IGST); {n_b2b} B2B sales; sales/purchases {ratio:.2f}; "
          f"{bills[0].date} to {bills[-1].date}")
    for b in (next(b for b in bills if b.interstate), next(b for b in bills if b.kind == "sale")):
        print(f"\n  {b.bill_id} {b.kind} {b.invoice_no} {b.date}  {b.seller.name} -> {b.buyer.name}")
        for l in b.lines:
            print(f"     {l.item_name:28} {l.qty:>5} {l.unit:6} @ {l.rate:>7}  "
                  f"taxable {l.taxable:>9}  GST {l.slab}%")
        print(f"     taxable {b.taxable_total}  CGST {b.cgst_total}  SGST {b.sgst_total}  "
              f"IGST {b.igst_total}  round-off {b.round_off}  TOTAL {b.total}")
    print("\nPASS: totals add up, IGST only when states differ, same seed -> same bills")


def _check_catalogue() -> None:
    names = [i.name for i in CATALOGUE]
    assert len(set(names)) == len(names), "duplicate item name"
    assert all(i.slab in VALID_SLABS for i in CATALOGUE), "item with a slab that no longer exists"
    assert all(0 < i.price_min <= i.price_max for i in CATALOGUE), "bad price range"
    assert set(ITEM_HSN) == set(names), "every catalogue item needs exactly one HSN heading"
    # Every supplier name used in the map must exist, and every category must have a seller.
    supplier_names = {name for name, _, _ in SUPPLIERS}
    assert set(SUPPLIER_CATEGORIES) == supplier_names, "supplier/category map mismatch"
    sold = {c for cats in SUPPLIER_CATEGORIES.values() for c in cats}
    assert {i.category for i in CATALOGUE} <= sold, "a category has no supplier"
    counts = {s: sum(1 for i in CATALOGUE if i.slab == s) for s in VALID_SLABS}
    print(f"\nCatalogue: {len(CATALOGUE)} items; per slab {counts}")
    shops = build_shops(random.Random(SEED))
    for sup in shops["suppliers"]:
        print(f"  {sup.name:30} sells {len(items_for_supplier(sup))} items")
    print("PASS: valid slabs only, unique names, every category has a supplier")


def _check_shops() -> None:
    shops = build_shops(random.Random(SEED))
    everyone = [shops["client"], *shops["suppliers"], *shops["b2b_customers"]]
    gstins = [s.gstin for s in everyone]
    assert all(is_valid_gstin(g) for g in gstins), "a shop has an invalid GSTIN"
    assert len(set(gstins)) == len(gstins), "duplicate GSTIN between shops"
    # The state code printed inside the GSTIN must match the shop's state.
    assert all(s.gstin[:2] == s.state_code for s in everyone)
    out_of_state = [s for s in shops["suppliers"] if s.state_code != HOME_STATE]
    assert len(out_of_state) == 3
    print("\nShops (all fictional):")
    for s in everyone:
        print(f"  {s.role:9} {s.state_code} {s.gstin}  {s.name}")
    print(f"PASS: {len(everyone)} shops, unique valid GSTINs, {len(out_of_state)} out-of-state suppliers")


def _self_check() -> None:
    rng = random.Random(SEED)
    print("Sample generated GSTINs (all fictional):")
    for state in [HOME_STATE, *OTHER_STATES]:
        g = make_gstin(rng, state)
        assert is_valid_gstin(g), g
        bad = corrupt_gstin(g, rng)
        assert not is_valid_gstin(bad), bad
        print(f"  state {state}: valid={g}   corrupted={bad}")
    # 1000 random GSTINs must all pass; their corrupted twins must all fail.
    for _ in range(1000):
        g = make_gstin(rng, HOME_STATE)
        assert is_valid_gstin(g) and not is_valid_gstin(corrupt_gstin(g, rng))
    print("PASS: 1000 generated GSTINs valid, 1000 corrupted ones rejected")


if __name__ == "__main__":
    _self_check()
    _check_shops()
    _check_catalogue()
    _check_bills()
    _check_planted()
    # The real run: render images (with blur/rotation), write truth files, check them.
    write_dataset(make_planted_bills())
    verify_dataset()
