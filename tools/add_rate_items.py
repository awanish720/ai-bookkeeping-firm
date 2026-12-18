"""Add common shop items to data/gst_rates.json, each one checked against the official GST rate chart.

    python -m tools.add_rate_items --chart CHART.pdf          # or  --text chart.txt (already extracted)

The chart is the one tools/verify_rates.py fetches through Olostep (official state tax department compilation of GST
rates, from the CBIC notifications). An item is added ONLY if a row of the chart, under the item's 4-digit HSN heading,
carries the item's slab AND contains the item's key words. Items with a conditional rate are named for the condition
(a bill line "Basmati Rice 5kg" is pre-packaged, so it takes the pre-packaged row; "Fresh Ginger" the fresh row). The
matching row's text is saved with the item as `basis`, so a human can read why. Items NOT in the table are never
guessed: the validator does not judge them and a bill whose old rate cannot be corrected stays pending.

Provenance: the rows used here came from reading the chart PDF directly (its SHA-256 equals the copy Olostep fetched
on 2026-12-05); a fresh `python -m tools.verify_rates` run through Olostep re-checks every slab in the table."""
import argparse
import io
import json
import re
from pathlib import Path

from tools.verify_rates import parse_chart

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "data" / "gst_rates.json"

# (name as printed on a bill, 4-digit HSN heading, slab, words that must appear in the chart row carrying that slab)
CANDIDATES = [
    ('Basmati Rice 5kg', '1006', 5, 'pre-packaged'),
    ('Whole Wheat Atta 5kg', '1101', 5, 'pre-packaged'),
    ('Maida 500g', '1101', 5, 'pre-packaged'),
    ('Rice Flour 500g', '1102', 5, 'flours'),
    ('Besan 500g', '1102', 5, 'flours'),
    ('Rava Suji 500g', '1103', 5, 'suji'),
    ('Chana Dal 1kg', '0713', 5, 'pre-packaged'),
    ('Urad Dal 1kg', '0713', 5, 'pre-packaged'),
    ('Masoor Dal 1kg', '0713', 5, 'pre-packaged'),
    ('Rajma 1kg', '0713', 5, 'pre-packaged'),
    ('Kabuli Chana 1kg', '0713', 5, 'pre-packaged'),
    ('Jaggery 500g', '1701', 5, 'pre-packaged'),
    ('Honey 250g', '0409', 5, 'pre-packaged'),
    ('Dried Tamarind 200g', '0813', 0, 'Tamarind'),
    ('Coconut', '0801', 0, 'Coconuts'),
    ('Cashew Nuts 250g', '0801', 5, 'Cashew'),
    ('Almonds 250g', '0802', 5, 'Almonds'),
    ('Raisins 250g', '0806', 5, 'raisins'),
    ('Dates 500g', '0804', 5, 'Dates'),
    ('Black Pepper 100g', '0904', 5, 'Pepper'),
    ('Cumin Seeds 100g', '0909', 5, 'cumin'),
    ('Coriander Seeds 100g', '0909', 5, 'coriander'),
    ('Fennel Seeds 100g', '0909', 5, 'fennel'),
    ('Cinnamon 50g', '0906', 5, 'Cinnamon'),
    ('Cloves 50g', '0907', 5, 'Cloves'),
    ('Cardamom 50g', '0908', 5, 'cardamoms'),
    ('Garam Masala 100g', '0910', 5, 'spices'),
    ('Palm Oil 1L', '1511', 5, 'Palm'),
    ('Soyabean Oil 1L', '1507', 5, 'Soya'),
    ('Mustard Oil 1L', '1514', 5, 'mustard'),
    ('Yoghurt 400g', '0403', 5, 'Yoghurt'),
    ('Cheese Slices 200g', '0406', 5, 'Cheese'),
    ('Milk Powder 500g', '0402', 5, 'Milk'),
    ('Fresh Milk 500ml', '0401', 0, 'Fresh milk'),
    ('Eggs Tray of 30', '0407', 0, 'eggs'),
    ('Potato', '0701', 0, 'Potatoes'),
    ('Tomato', '0702', 0, 'Tomatoes'),
    ('Onion', '0703', 0, 'Onions'),
    ('Garlic', '0703', 0, 'garlic'),
    ('Banana', '0803', 0, 'Bananas'),
    ('Watermelon', '0807', 0, 'Melons'),
    ('Okra Brinjal Beans (fresh vegetables)', '0709', 0, 'Other vegetables'),
    ('Fresh Ginger', '0910', 0, 'Fresh ginger'),
    ('Fresh Fish', '0302', 0, 'Fish'),
    ('Bread 400g', '1905', 0, 'Bread'),
    ('Papad 200g', '1905', 0, 'Pappad'),
    ('Rusk 200g', '1905', 5, 'Rusks'),
    ('Cake 250g', '1905', 5, 'cakes'),
    ('Corn Flakes 475g', '1904', 5, 'Corn flakes'),
    ('Vermicelli 440g', '1902', 5, 'Vermicelli'),
    ('Instant Noodles 70g', '1902', 5, 'Pasta'),
    ('Tomato Ketchup 500g', '2103', 5, 'sauces'),
    ('Fruit Jam 500g', '2007', 5, 'Jams'),
    ('Mango Pickle 400g', '2001', 5, 'Vegetables, fruit'),
    ('Tomato Puree 200g', '2002', 5, 'Tomatoes'),
    ('Ice Cream 500ml', '2105', 5, 'Ice cream'),
    ('Fruit Juice 1L', '2009', 5, 'juices'),
    ('Soya Milk 200ml', '2202', 5, 'Soya milk'),
    ('Fruit Pulp Drink 200ml', '2202', 5, 'Fruit pulp'),
    ('Energy Drink 250ml', '2202', 40, 'Caffeinated'),
    ('Soda 600ml', '2202', 40, 'aerated'),
    ('Candy Pack 100g', '1704', 5, 'confectionary'),
    ('Pan Masala 50g', '2106', 40, 'Pan masala'),
    ('Instant Coffee 50g', '2101', 5, 'Extracts'),
    ('Tooth Powder 100g', '3306', 5, 'Tooth powder'),
    ('Dental Floss', '3306', 5, 'Dental floss'),
    ('Mouthwash 250ml', '3306', 18, 'oral or dental'),
    ('Shaving Cream 70g', '3307', 5, 'Shaving cream'),
    ('Deodorant 150ml', '3307', 18, 'deodorants'),
    ('Agarbatti Pack', '3307', 5, 'Agarbatti'),
    ('Perfume 50ml', '3303', 18, 'Perfumes'),
    ('Talcum Powder 200g', '3304', 5, 'Talcum'),
    ('Face Cream 50g', '3304', 18, 'Beauty'),
    ('Kumkum 50g', '3304', 0, 'Kumkum'),
    ('Hair Oil 200ml', '3305', 5, 'Hair oil'),
    ('Sanitary Pads 10s', '9619', 0, 'Sanitary'),
    ('Baby Diapers 20s', '9619', 5, 'All goods'),
    ('Toilet Paper Roll', '4818', 18, 'Toilet paper'),
    ('Hair Comb', '9615', 5, 'Combs'),
    ('Laundry Soap Bar 250g', '3401', 18, 'Soap'),
    ('Candles Pack', '3406', 5, 'Candles'),
    ('Mosquito Repellent Liquid', '3808', 18, 'Insecticides'),
    ('Shoe Polish 40g', '3405', 18, 'Polishes'),
    ('Plastic Bucket 15L', '3924', 18, 'household'),
    ('Plastic Mug', '3924', 18, 'household'),
    ('Plastic Carry Bags 1kg', '3923', 18, 'Articles for the conveyance'),
    ('Steel Vessel 2L', '7323', 5, 'Utensils'),
    ('Aluminium Pressure Cooker 5L', '7615', 5, 'Utensils'),
    ('Steel Scrubber', '7323', 18, 'scourers'),
    ('Glass Tumbler', '7013', 18, 'Glassware'),
    ('Steel Spoon Set', '8215', 18, 'Spoons'),
    ('Kitchen Knife', '8211', 18, 'Knives'),
    ('Umbrella', '6601', 5, 'Umbrellas'),
    ('Notebook 172 pages', '4820', 0, 'notebooks'),
    ('Account Book', '4820', 18, 'account books'),
    ('Pencil Box of 10', '9608', 0, 'Pencils'),
    ('Ball Pen Pack of 10', '9608', 18, 'Ball point'),
    ('Eraser', '4016', 0, 'Erasers'),
    ('Rubber Bands 100g', '4016', 5, 'Rubber bands'),
    ('School Textbook', '4901', 0, 'Printed books'),
    ('Newspaper', '4902', 0, 'Newspapers'),
    ('Fevicol Glue 100g', '3506', 18, 'glues'),
    ('Cello Tape', '3919', 18, 'Self-adhesive'),
    ('Wall Paint 4L', '3208', 18, 'Paints'),
    ('Putty 1kg', '3214', 18, 'putty'),
    ('Cement 50kg', '2523', 18, 'Portland cement'),
    ('Iron Nails 1kg', '7317', 18, 'Nails'),
    ('Screws Box', '7318', 18, 'Screws'),
    ('Padlock', '8301', 18, 'Padlocks'),
    ('Door Hinges Pair', '8302', 18, 'mountings'),
    ('Water Tap', '8481', 18, 'Taps'),
    ('PVC Pipe 1m', '3917', 18, 'pipes'),
    ('Electrical Switch', '8536', 18, 'switching'),
    ('LED Bulb 9W', '8539', 18, 'lamps'),
    ('Copper Wire Roll', '8544', 18, 'wire'),
    ('Wash Basin', '3922', 18, 'wash-basins'),
    ('AA Batteries Pack', '8506', 18, 'batteries'),
    ('Mobile Phone', '8517', 18, 'All goods'),
    ('Paracetamol Tablets', '3004', 5, 'Medicaments'),
    ('Bandage Roll', '3005', 5, 'bandages'),
    ('Cotton Wool 100g', '3005', 5, 'Wadding'),
    ('Clinical Thermometer', '9025', 5, 'medical'),
]


def find_row(rows: list, hsn: str, slab: int, words: str):
    """The first chart row under this heading with this slab whose text contains the key words, else None."""
    for r in rows:
        if re.search(r"(?<!\d)" + hsn, r["heading_text"][:50]) and r["rate"] == slab and words.lower() in r["heading_text"].lower():
            return r
    return None


def build(rows: list, table: dict, candidates=CANDIDATES) -> tuple:
    """Returns (items added, problems). Existing items are never changed or removed."""
    added, problems = {}, []
    for name, hsn, slab, words in candidates:
        if name in table["items"]:
            continue
        row = find_row(rows, hsn, slab, words)
        if row is None:
            problems.append(f"{name}: no chart row under {hsn} with {slab}% containing '{words}'")
        else:
            added[name] = {"slab": slab, "hsn": hsn, "basis": row["heading_text"][:110]}
    return added, problems


def main() -> None:
    ap = argparse.ArgumentParser(description="Add chart-checked items to data/gst_rates.json.")
    ap.add_argument("--chart", type=Path, help="the chart PDF")
    ap.add_argument("--text", type=Path, help="the chart's extracted text instead of the PDF")
    args = ap.parse_args()
    if args.chart:
        import pypdf
        text = "\n".join(p.extract_text() or "" for p in pypdf.PdfReader(io.BytesIO(args.chart.read_bytes())).pages)
    elif args.text:
        text = args.text.read_text()
    else:
        raise SystemExit("Give --chart CHART.pdf or --text chart.txt")
    table = json.loads(TABLE.read_text(encoding="utf-8"))
    added, problems = build(parse_chart(text), table)
    for p in problems:
        print("NOT ADDED:", p)
    table["items"].update(added)
    TABLE.write_text(json.dumps(table, indent=2) + "\n", encoding="utf-8")
    print(f"Added {len(added)} items; the table now has {len(table['items'])}.")


if __name__ == "__main__":
    main()
