"""Tests for bulk JSON receipt import preview, dedup, and saving."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_receipt(barcode: str, tx_date: str, item_num: str, desc: str, amount: float) -> dict:
    return {
        "warehouseNumber": "1001",
        "transactionDate": tx_date,
        "transactionBarcode": barcode,
        "itemArray": [
            {
                "itemNumber": item_num,
                "itemDescription01": desc,
                "unit": 1,
                "amount": amount,
            }
        ],
    }


def test_bulk_json_upload_preview_and_import_skips_duplicates(tmp_path: Path):
    cfg = Settings(
        data_dir=tmp_path / "data",
        sync_interval_minutes=0,
        enable_coupon_feed_sync=False,
    )
    bundle = {
        "data": {
            "receiptsWithCounts": {
                "receipts": [
                    _make_receipt("21000100000002612010001", "2026-12-01", "1648210", "HUGGIES PLUS", 49.99),
                    _make_receipt("21000100000002612020002", "2026-12-02", "1884210", "KS PAPER TOWELS", 22.99),
                    # In-file duplicate of the first receipt
                    _make_receipt("21000100000002612010001", "2026-12-01", "1648210", "HUGGIES PLUS", 49.99),
                    # Empty receipt with no valid items
                    {"warehouseNumber": "1001", "transactionDate": "2026-12-03", "transactionBarcode": "21000100000002612030003", "itemArray": []},
                ]
            }
        }
    }
    raw_bytes = json.dumps(bundle).encode("utf-8")

    with TestClient(create_app(cfg)) as client:
        # 1. Preview upload shows accurate new / duplicate / empty counts
        prev = client.post(
            "/api/receipts/parse-upload",
            files={"file": ("receipts.json", raw_bytes, "application/json")},
        )
        assert prev.status_code == 200
        pdata = prev.json()
        assert pdata["bulk"] is True
        assert pdata["receipt_count"] == 4
        assert pdata["new_count"] == 2
        assert pdata["duplicate_count"] == 1
        assert pdata["empty_count"] == 1

        # 2. Import commits the 2 valid unique receipts and skips the other 2
        imp = client.post("/api/receipts/import", content=raw_bytes, headers={"Content-Type": "application/json"})
        assert imp.status_code == 200
        idata = imp.json()
        assert idata["bulk"] is True
        assert idata["imported_count"] == 2
        assert idata["skipped_duplicate_count"] == 1
        assert idata["skipped_empty_count"] == 1

        # 3. Re-importing the exact same bundle skips all previously saved receipts
        imp2 = client.post("/api/receipts/import", content=raw_bytes, headers={"Content-Type": "application/json"})
        assert imp2.status_code == 200
        i2data = imp2.json()
        assert i2data["imported_count"] == 0
        assert i2data["skipped_duplicate_count"] == 3
        assert i2data["skipped_empty_count"] == 1

        # Verify total saved receipts = 2
        listed = client.get("/api/receipts").json()["receipts"]
        assert len(listed) == 2


def test_single_json_import_blocks_duplicate_with_409(tmp_path: Path):
    cfg = Settings(
        data_dir=tmp_path / "data",
        sync_interval_minutes=0,
        enable_coupon_feed_sync=False,
    )
    single = _make_receipt("21000100000002612100001", "2026-12-10", "1648210", "HUGGIES PLUS", 49.99)
    raw = json.dumps(single)

    with TestClient(create_app(cfg)) as client:
        r1 = client.post("/api/receipts/import", content=raw, headers={"Content-Type": "application/json"})
        assert r1.status_code == 200
        assert r1.json()["imported_count"] == 1

        r2 = client.post("/api/receipts/import", content=raw, headers={"Content-Type": "application/json"})
        assert r2.status_code == 409

        r3 = client.post(
            "/api/receipts/import?allow_duplicates=true",
            content=raw,
            headers={"Content-Type": "application/json"},
        )
        assert r3.status_code == 200
