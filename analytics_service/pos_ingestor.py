"""
analytics_service/pos_ingestor.py
──────────────────────────────────
POS CSV parser, deduplicator, and database loader.

Deduplication Logic
-------------------
Raw CSV rows represent individual line items (one SKU per row).  A single
customer visit generates one invoice with potentially multiple line items.
We deduplicate on ``invoice_number`` (not ``order_id``) to count unique
billable transactions — the numerator for the conversion rate formula.

    Raw CSV rows  →  GROUP BY invoice_number  →  COUNT DISTINCT  =  N purchases

Sample Data Generation
----------------------
If the configured POS CSV path does not exist, ``ensure_pos_csv()`` generates
a realistic 63-invoice sample covering the same date as the video footage
(STORE_DATE).  This ensures `docker compose up` works with no manual data
preparation while the real Brigade Bangalore CSV can be dropped in later.
"""

from __future__ import annotations

import csv
import json
import os
import random
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from shared.db import db_connection
from shared.logger import get_logger

log = get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Sample data generation
# ─────────────────────────────────────────────────────────────────────────────

_SALESPERSONS = [
    "Ravi Kumar", "Priya Sharma", "Anil Nair", "Deepa Menon", "Suresh Reddy",
]

_CUSTOMERS_63 = [
    "Aarav Sharma", "Aditi Nair", "Akash Reddy", "Amara Singh", "Anika Iyer",
    "Ananya Krishnan", "Arjun Patel", "Aryan Gupta", "Avni Menon", "Ayaan Khan",
    "Bharat Joshi", "Chetan Sinha", "Deepa Verma", "Dev Malhotra", "Diya Kapoor",
    "Esha Bose", "Farida Sheikh", "Gaurav Tiwari", "Geeta Pillai", "Harish Rao",
    "Isha Desai", "Ishaan Mehta", "Jatin Kumar", "Kavya Nambiar", "Kiara Choudhary",
    "Kiran Agarwal", "Kunal Mishra", "Lakshmi Rajan", "Manav Thakur",
    "Meera Subramaniam", "Mihir Shah", "Monika Srivastava", "Naveen Nair",
    "Nidhi Jain", "Nikhil Bhatt", "Nisha Iyer", "Pallavi Krishnaswamy",
    "Parth Bajaj", "Pooja Dixit", "Pranav Kulkarni", "Priya Natarajan",
    "Rahul Sharma", "Rajan Gopalan", "Rakesh Pandey", "Riya Pillai",
    "Rohit Bansal", "Sachin Dubey", "Sakshi Aggarwal", "Sanjay Shetty",
    "Sara Khan", "Shivani Saxena", "Shreya Chatterjee", "Siddharth Nair",
    "Sneha Ramesh", "Soham Bhatia", "Supriya Rao", "Tanvi Mehra",
    "Usha Krishnan", "Varun Chopra", "Vidya Sundaram", "Vikram Ahuja",
    "Yash Kothari", "Zara Ahmed",
]

_SKUS = [
    ("SKU-SHIRTS-M-001", "SHIRTS",  (499,  1999)),
    ("SKU-SHIRTS-M-002", "SHIRTS",  (599,  2199)),
    ("SKU-SHIRTS-F-001", "SHIRTS",  (449,  1799)),
    ("SKU-PANTS-M-001",  "PANTS",   (999,  2999)),
    ("SKU-PANTS-F-001",  "PANTS",   (899,  2699)),
    ("SKU-JEANS-M-001",  "JEANS",   (1299, 3499)),
    ("SKU-JEANS-F-001",  "JEANS",   (1199, 3299)),
    ("SKU-JACKET-001",   "JACKET",  (2499, 5999)),
    ("SKU-JACKET-002",   "JACKET",  (3499, 7999)),
    ("SKU-KURTA-001",    "KURTA",   (799,  2499)),
    ("SKU-SAREE-001",    "SAREE",   (1999, 8999)),
    ("SKU-SUIT-M-001",   "SUIT",    (3999, 12999)),
    ("SKU-SHOES-M-001",  "SHOES",   (1499, 4999)),
    ("SKU-SHOES-F-001",  "SHOES",   (1299, 3999)),
    ("SKU-BAGS-001",     "BAGS",    (999,  3999)),
    ("SKU-ACCESSORIES",  "ACCESS",  (299,  999)),
    ("SKU-WATCHES-001",  "WATCHES", (1999, 8999)),
    ("SKU-BELT-001",     "BELT",    (399,  799)),
]

_CSV_FIELDS = [
    "order_id", "invoice_number", "order_time", "customer_name",
    "qty", "GMV", "NMV", "sku", "salesperson_name",
]


def generate_sample_csv(output_path: str, store_date: str = "2026-04-10") -> None:
    """
    Write a 63-invoice sample POS CSV to *output_path*.

    Generates realistic billing data for the Brigade Road store:
    - Timestamps distributed across 10:00–19:30 with lunch/evening peaks.
    - 1–3 items per invoice (single SKU per line item = multiple rows).
    - GMV and NMV values drawn from realistic category price ranges.
    - Exactly 63 unique ``invoice_number`` values (our conversion numerator).
    """
    rng = random.Random(42)
    base_dt = datetime.strptime(f"{store_date} 10:00:00", "%Y-%m-%d %H:%M:%S")
    day_minutes = 9 * 60   # 10:00 to 19:00 = 9 hours

    rows: list[dict] = []
    order_seq = 1

    for idx, customer in enumerate(_CUSTOMERS_63):
        invoice = f"INV-2026-{idx + 1:05d}"

        # Time: mild bimodal peaks at 12h and 17h (relative to 10:00 start)
        r = rng.random()
        if r < 0.4:
            frac = rng.gauss(0.33, 0.1)   # peak at ~13:00
        else:
            frac = rng.gauss(0.75, 0.1)   # peak at ~16:45
        frac = max(0.0, min(0.99, frac))
        offset_mins = int(frac * day_minutes)
        order_time = base_dt + timedelta(minutes=offset_mins)

        n_items = rng.choices([1, 2, 3], weights=[0.55, 0.35, 0.10])[0]
        chosen_skus = rng.sample(_SKUS, n_items)

        for sku_code, _cat, (lo, hi) in chosen_skus:
            gmv = round(rng.uniform(lo, hi), 2)
            nmv = round(gmv * rng.uniform(0.82, 0.88), 2)
            qty = rng.choices([1, 2], weights=[0.85, 0.15])[0]

            rows.append({
                "order_id":        f"ORD-2026-{order_seq:05d}",
                "invoice_number":  invoice,
                "order_time":      order_time.strftime("%Y-%m-%d %H:%M:%S"),
                "customer_name":   customer,
                "qty":             qty,
                "GMV":             gmv,
                "NMV":             nmv,
                "sku":             sku_code,
                "salesperson_name":rng.choice(_SALESPERSONS),
            })
            order_seq += 1

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=_CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    log.info(
        "sample_csv_generated",
        path=output_path,
        rows=len(rows),
        unique_invoices=len(_CUSTOMERS_63),
    )


def ensure_pos_csv(csv_path: str, store_date: str) -> str:
    """
    Check if *csv_path* exists and is non-empty.  If not, generate sample data
    in /db/sample_pos.csv.

    Returns the path to the valid CSV file to ingest.
    """
    p = Path(csv_path)
    if p.exists() and p.stat().st_size > 0:
        log.info("pos_csv_found", path=csv_path, size_bytes=p.stat().st_size)
        return csv_path

    sample_path = "/db/sample_pos.csv"
    log.warning(
        "pos_csv_missing_generating_sample",
        path=csv_path,
        note="Drop the real Brigade Bangalore CSV here to use live data",
    )
    generate_sample_csv(sample_path, store_date=store_date)
    return sample_path


# ─────────────────────────────────────────────────────────────────────────────
# CSV parsing and DB loading
# ─────────────────────────────────────────────────────────────────────────────

def ingest_pos_csv(
    csv_path: str,
    db_path: str,
    invoice_col: str = "invoice_number",
    time_col: str = "order_time",
    gmv_col: str = "GMV",
    nmv_col: str = "NMV",
) -> int:
    """
    Parse the POS CSV, deduplicate on *invoice_col*, and load into the
    ``pos_transactions`` table.

    Deduplication: rows sharing the same invoice_number are grouped.
    GMV, NMV, qty are summed; first-seen order_id, order_time, customer_name
    and salesperson are kept; all SKUs are collected into a JSON array.

    Parameters
    ----------
    csv_path:    Absolute path to the CSV file.
    db_path:     SQLite DB path.
    invoice_col: Column name for the unique invoice identifier.
    time_col:    Column name for the transaction timestamp.
    gmv_col:     Gross merchandise value column.
    nmv_col:     Net merchandise value column.

    Returns
    -------
    int: Number of unique invoices loaded.

    Raises
    ------
    FileNotFoundError: If *csv_path* does not exist.
    KeyError:          If a required column is missing from the CSV.
    """
    if not Path(csv_path).exists():
        raise FileNotFoundError(f"POS CSV not found: {csv_path}")

    # ── Read and group by invoice ──────────────────────────────────────────
    invoices: dict[str, dict] = {}

    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)

        if reader.fieldnames is None:
            raise ValueError(f"Empty or header-less CSV: {csv_path}")

        fields = [f.strip() for f in reader.fieldnames]
        if invoice_col not in fields:
            raise KeyError(
                f"Column '{invoice_col}' not found in CSV. "
                f"Available columns: {fields}"
            )

        raw_row_count = 0
        for raw_row in reader:
            row = {k.strip(): v.strip() for k, v in raw_row.items()}
            inv_id = row.get(invoice_col, "").strip()
            if not inv_id:
                continue
            raw_row_count += 1

            if inv_id not in invoices:
                invoices[inv_id] = {
                    "invoice_number": inv_id,
                    "order_id":       row.get("order_id", ""),
                    "order_time":     row.get(time_col, ""),
                    "customer_name":  row.get("customer_name", ""),
                    "salesperson":    row.get("salesperson_name", ""),
                    "total_gmv":      0.0,
                    "total_nmv":      0.0,
                    "total_qty":      0,
                    "line_item_count":0,
                    "skus":           [],
                }

            inv = invoices[inv_id]
            try:
                inv["total_gmv"] += float(row.get(gmv_col) or 0)
            except ValueError:
                pass
            try:
                inv["total_nmv"] += float(row.get(nmv_col) or 0)
            except ValueError:
                pass
            try:
                inv["total_qty"] += int(row.get("qty") or 0)
            except ValueError:
                pass
            sku = row.get("sku", "").strip()
            if sku and sku not in inv["skus"]:
                inv["skus"].append(sku)
            inv["line_item_count"] += 1

    log.info(
        "pos_csv_parsed",
        path=csv_path,
        raw_rows=raw_row_count,
        unique_invoices=len(invoices),
    )

    if not invoices:
        log.warning("pos_csv_no_valid_rows", path=csv_path)
        return 0

    # ── Insert into DB ─────────────────────────────────────────────────────
    db_rows = []
    for inv in invoices.values():
        db_rows.append({
            "invoice_number":  inv["invoice_number"],
            "order_id":        inv["order_id"],
            "order_time":      inv["order_time"],
            "customer_name":   inv["customer_name"],
            "salesperson":     inv["salesperson"],
            "total_gmv":       round(inv["total_gmv"], 2),
            "total_nmv":       round(inv["total_nmv"], 2),
            "total_qty":       inv["total_qty"],
            "line_item_count": inv["line_item_count"],
            "skus":            json.dumps(inv["skus"]),
        })

    with db_connection(db_path) as conn:
        conn.execute("DELETE FROM pos_transactions")   # idempotent reload
        conn.executemany(
            """
            INSERT INTO pos_transactions
                (invoice_number, order_id, order_time, customer_name, salesperson,
                 total_gmv, total_nmv, total_qty, line_item_count, skus)
            VALUES
                (:invoice_number, :order_id, :order_time, :customer_name,
                 :salesperson, :total_gmv, :total_nmv, :total_qty,
                 :line_item_count, :skus)
            """,
            db_rows,
        )

    log.info(
        "pos_data_loaded",
        unique_invoices=len(db_rows),
        total_gmv=round(sum(r["total_gmv"] for r in db_rows), 2),
    )
    return len(db_rows)
