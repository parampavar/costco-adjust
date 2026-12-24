"""Tests for Costco receipt parser."""

from datetime import date
from pathlib import Path

from app.services.parser import parse_json_receipt, parse_receipt_text

WAREHOUSES = [
    {"id": 1, "code": "1001", "name": "Main Street", "address": "1000 Main St, Anytown, USA 12345", "is_primary": 1},
    {"id": 2, "code": "1002", "name": "Westside", "address": "2000 West Ave, Anytown, USA 12345", "is_primary": 0},
]


def test_parse_sample_costco_receipt():
    sample = Path("sample_data/sample_receipt.txt").read_text(encoding="utf-8")
    parsed = parse_receipt_text(sample, WAREHOUSES, fallback_date=date(2026, 12, 21))

    assert parsed["purchase_date"] == "2026-11-25"
    assert parsed["warehouse_id"] == 1
    assert parsed["channel"] == "warehouse"
    assert parsed["receipt_number"] == "21000100000002611250001"
    assert parsed["subtotal"] == 126.95
    assert len(parsed["items"]) == 4

    huggies = parsed["items"][0]
    assert huggies["item_number"] == "1648210"
    assert huggies["unit_price_paid"] == 49.99
    assert huggies["instant_savings_applied"] == 0.0

    # Discount line "345678 /1290411 6.00-" attaches to Charmin
    charmin = parsed["items"][1]
    assert charmin["item_number"] == "1290411"
    assert charmin["unit_price_paid"] == 29.99
    assert charmin["instant_savings_applied"] == 6.00

    # Quantity multiplier "2 @ 14.99 29.98" attaches to Chobani
    chobani = parsed["items"][2]
    assert chobani["item_number"] == "1503982"
    assert chobani["qty"] == 2.0
    assert chobani["unit_price_paid"] == 14.99


def test_parse_west_warehouse_and_online_detection():
    west_text = """
    COSTCO WHOLESALE #1002
    2000 West Ave
    12/10/2026
    9876543  ROTISSERIE CHICKEN   4.99 N
    """
    parsed_w = parse_receipt_text(west_text, WAREHOUSES, fallback_date=date(2026, 12, 21))
    assert parsed_w["warehouse_id"] == 2
    assert parsed_w["channel"] == "warehouse"
    assert parsed_w["purchase_date"] == "2026-12-10"

    online_text = """
    Costco.com Online Order #W123456789
    Order Date: December 12, 2026
    1122334  DYSON V10 VACUUM  399.99
    """
    parsed_o = parse_receipt_text(online_text, WAREHOUSES, fallback_date=date(2026, 12, 21))
    assert parsed_o["channel"] == "online"
    assert parsed_o["warehouse_id"] is None
    assert parsed_o["purchase_date"] == "2026-12-12"


def test_parse_json_extension_payload():
    raw = """
    {
      "warehouseNumber": "1001",
      "transactionDate": "2026-12-01",
      "itemArray": [
        {"itemNumber": "1648210", "itemDescription01": "HUGGIES PLUS 4", "unit": 2, "amount": 99.98}
      ]
    }
    """
    parsed = parse_json_receipt(raw, WAREHOUSES, fallback_date=date(2026, 12, 21))
    assert parsed["warehouse_id"] == 1
    assert parsed["purchase_date"] == "2026-12-01"
    assert len(parsed["items"]) == 1
    assert parsed["items"][0]["qty"] == 2.0
    assert parsed["items"][0]["unit_price_paid"] == 49.99


def test_parse_real_costco_app_receipt_markers():
    app_text = """
    MAIN STREET #1001
    1000 MAIN ST
    21000100000002611250001
    3 @ 3.99
    E       782796 ***KSWTR40PK        11.97 N
    E       2084516 FRUIT TRAY         24.99 Y
            1648210 HUGGIES SZ5        49.99 2
    2 @7.99
    E       1142830 ORG MEDITERR       15.98 N
    SUBTOTAL                           102.93
    11/25/2026 19:42 1001 204 457 704
    """
    parsed = parse_receipt_text(app_text, WAREHOUSES, fallback_date=date(2026, 12, 21))
    assert parsed["warehouse_id"] == 1
    assert parsed["purchase_date"] == "2026-11-25"
    assert parsed["receipt_number"] == "21000100000002611250001"
    assert parsed["subtotal"] == 102.93
    assert parsed["warnings"] == []
    assert len(parsed["items"]) == 4
    assert parsed["items"][0]["item_number"] == "782796"
    assert parsed["items"][0]["qty"] == 3.0
    assert parsed["items"][0]["unit_price_paid"] == 3.99
    assert parsed["items"][1]["item_number"] == "2084516"
    assert parsed["items"][1]["unit_price_paid"] == 24.99
    assert parsed["items"][2]["item_number"] == "1648210"
    assert parsed["items"][2]["unit_price_paid"] == 49.99
    assert parsed["items"][3]["qty"] == 2.0
    assert parsed["items"][3]["unit_price_paid"] == 7.99


def test_parse_warns_on_subtotal_mismatch():
    text = """
    COSTCO WHOLESALE #1001
    11/25/2026
    1290411 CHARMIN ULTRA 29.99 N
    SUBTOTAL 79.98
    """
    parsed = parse_receipt_text(text, WAREHOUSES, fallback_date=date(2026, 12, 21))
    assert len(parsed["items"]) == 1
    assert any("subtotal is $79.98" in w for w in parsed["warnings"])


def test_instant_savings_footer_summary_is_not_item_discount():
    """Footer 'INSTANT SAVINGS $X.XX' is a receipt-level summary, not an item discount.

    Regression test for sample_receipt2.txt: the summary line must not be
    attached to the last parsed item (which caused a $10 subtotal mismatch).
    """
    sample = Path("sample_data/sample_receipt2.txt").read_text(encoding="utf-8")
    warehouses = [
        {"id": 1, "code": "1341", "name": "Pleasanton", "address": "7200 Johnson Drive, Pleasanton, CA 94588", "is_primary": 1},
    ]
    parsed = parse_receipt_text(sample, warehouses, fallback_date=date(2025, 1, 20))

    assert parsed["purchase_date"] == "2026-12-05"  # footer "12/05/202618:44" (time glued to year)
    assert parsed["warehouse_id"] == 1
    assert parsed["receipt_number"] == "21134100304962612051844"
    assert parsed["subtotal"] == 91.60
    assert parsed["warnings"] == []
    assert len(parsed["items"]) == 8

    pant = next(i for i in parsed["items"] if i["item_number"] == "2007636")
    assert pant["qty"] == 2.0
    assert pant["unit_price_paid"] == 14.99
    assert pant["instant_savings_applied"] == 5.00  # $10 coupon split across qty 2

    last = parsed["items"][-1]
    assert last["item_number"] == "41400"
    assert last["instant_savings_applied"] == 0.0  # footer summary NOT applied here


def test_tpd_numeric_reference_attaches_to_referenced_item():
    """TPD/1234567 (numeric reference) must attach to that item, not the last item."""
    text = """
    E   1234567 HUGGIES PLUS 4   49.99 N
    E   7654321 KIRKLAND TP      21.99 N
     TPD/1234567  4.00-
    SUBTOTAL 67.98
    """
    parsed = parse_receipt_text(text, WAREHOUSES, fallback_date=date(2026, 12, 21))
    huggies, tp = parsed["items"]
    assert huggies["item_number"] == "1234567"
    assert huggies["instant_savings_applied"] == 4.00
    assert tp["item_number"] == "7654321"
    assert tp["instant_savings_applied"] == 0.0
