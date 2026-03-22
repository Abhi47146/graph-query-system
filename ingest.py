"""
ingest.py — Load all JSONL dataset files into SQLite.

Handles both named files (billing_document_headers.jsonl) and
partition-style files (part-20251119-133433-228.jsonl) by sniffing
the first record's keys and matching against known table signatures.

Usage:
    python ingest.py --data-dir ./data --db ./data/graph.db
"""

import argparse
import json
import re
import sqlite3
from pathlib import Path


# ---------------------------------------------------------------------------
# camelCase → snake_case
# ---------------------------------------------------------------------------

def to_snake(name: str) -> str:
    s1 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    return re.sub(r"([a-z\d])([A-Z])", r"\1_\2", s1).lower()


# ---------------------------------------------------------------------------
# Table signatures — unique key sets that identify each table
# ---------------------------------------------------------------------------

TABLE_SIGNATURES = [
    {
        "table": "billing_document_headers",
        "required": {"billingDocument", "billingDocumentType", "soldToParty", "totalNetAmount"},
        "forbidden": {"billingDocumentItem"},
    },
    {
        "table": "billing_document_items",
        "required": {"billingDocument", "billingDocumentItem", "material"},
        "forbidden": set(),
    },
    {
        "table": "billing_document_cancellations",
        "required": {"billingDocument", "cancelledBillingDocument"},
        "forbidden": {"billingDocumentItem", "soldToParty", "totalNetAmount"},
    },
    {
        "table": "sales_order_headers",
        "required": {"salesOrder", "salesOrderType", "soldToParty"},
        "forbidden": {"salesOrderItem"},
    },
    {
        "table": "sales_order_items",
        "required": {"salesOrder", "salesOrderItem", "material"},
        "forbidden": {"scheduleLine"},
    },
    {
        "table": "sales_order_schedule_lines",
        "required": {"salesOrder", "salesOrderItem", "scheduleLine"},
        "forbidden": set(),
    },
    {
        "table": "outbound_delivery_headers",
        "required": {"deliveryDocument", "shippingPoint"},
        "forbidden": {"deliveryDocumentItem"},
    },
    {
        "table": "outbound_delivery_headers",
        "required": {"deliveryDocument", "deliveryDocumentType"},
        "forbidden": {"deliveryDocumentItem"},
    },
    {
        "table": "outbound_delivery_items",
        "required": {"deliveryDocument", "deliveryDocumentItem"},
        "forbidden": set(),
    },
    {
        "table": "journal_entry_items",
        "required": {"accountingDocument", "fiscalYear", "ledgerGLLineItem"},
        "forbidden": set(),
    },
    {
        "table": "payments",
        "required": {"accountingDocument", "fiscalYear", "customer"},
        "forbidden": {"ledgerGLLineItem", "billingDocument"},
    },
    {
        "table": "business_partners",
        "required": {"businessPartner", "businessPartnerName"},
        "forbidden": {"streetName", "cityName"},
    },
    {
        "table": "business_partner_addresses",
        "required": {"businessPartner", "cityName"},
        "forbidden": {"businessPartnerName"},
    },
    {
        "table": "products",
        "required": {"product", "productType", "baseUnit"},
        "forbidden": {"productDescription", "plant", "storageLocation"},
    },
    {
        "table": "product_descriptions",
        "required": {"product", "language", "productDescription"},
        "forbidden": set(),
    },
    {
        "table": "product_plants",
        "required": {"product", "plant"},
        "forbidden": {"storageLocation", "productDescription", "productType"},
    },
    {
        "table": "product_storage_locations",
        "required": {"product", "plant", "storageLocation"},
        "forbidden": set(),
    },
    {
        "table": "plants",
        "required": {"plant", "plantName"},
        "forbidden": {"product"},
    },
    {
        "table": "customer_company_assignments",
        "required": {"customer", "companyCode"},
        "forbidden": {"salesOrganization", "distributionChannel"},
    },
    {
        "table": "customer_sales_area_assignments",
        "required": {"customer", "salesOrganization", "distributionChannel"},
        "forbidden": set(),
    },
]

# Explicit stem→table map for named files
FILE_TABLE_MAP = {
    "billing_document_headers":                "billing_document_headers",
    "billing_document_items":                  "billing_document_items",
    "billing_document_cancellations":          "billing_document_cancellations",
    "sales_order_headers":                     "sales_order_headers",
    "sales_order_items":                       "sales_order_items",
    "sales_order_schedule_lines":              "sales_order_schedule_lines",
    "outbound_delivery_headers":               "outbound_delivery_headers",
    "outbound_delivery_items":                 "outbound_delivery_items",
    "journal_entry_items_accounts_receivable": "journal_entry_items",
    "journal_entry_items":                     "journal_entry_items",
    "payments_accounts_receivable":            "payments",
    "payments":                                "payments",
    "business_partners":                       "business_partners",
    "business_partner_addresses":              "business_partner_addresses",
    "products":                                "products",
    "product_descriptions":                    "product_descriptions",
    "product_plants":                          "product_plants",
    "product_storage_locations":               "product_storage_locations",
    "plants":                                  "plants",
    "customer_company_assignments":            "customer_company_assignments",
    "customer_sales_area_assignments":         "customer_sales_area_assignments",
}


def detect_table_by_keys(keys: set) -> str | None:
    best, best_score = None, -1
    for sig in TABLE_SIGNATURES:
        if not sig["required"].issubset(keys):
            continue
        if sig["forbidden"] and sig["forbidden"].intersection(keys):
            continue
        score = len(sig["required"].intersection(keys))
        if score > best_score:
            best_score = score
            best = sig["table"]
    return best


def resolve_table_name(filepath: Path, first_record: dict | None) -> str | None:
    stem = re.sub(r"^\d+_", "", filepath.stem)  # strip numeric prefix

    # Direct name match
    if stem in FILE_TABLE_MAP:
        return FILE_TABLE_MAP[stem]

    # Sniff by key signature
    if first_record:
        return detect_table_by_keys(set(first_record.keys()))

    return None


# ---------------------------------------------------------------------------
# Ingest one file into a table (creates or appends)
# ---------------------------------------------------------------------------

def ingest_file(filepath: Path, conn: sqlite3.Connection, table: str) -> int:
    records = []
    with open(filepath, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

    if not records:
        return 0

    # Flatten nested objects (e.g. creationTime: {hours, minutes, seconds})
    flat = []
    for r in records:
        row = {}
        for k, v in r.items():
            if isinstance(v, dict):
                for sk, sv in v.items():
                    row[to_snake(k) + "_" + to_snake(sk)] = sv
            else:
                row[to_snake(k)] = v
        flat.append(row)

    # Collect all columns (preserving order, deduped)
    all_cols: list[str] = []
    seen: set[str] = set()
    for row in flat:
        for k in row:
            if k not in seen:
                all_cols.append(k)
                seen.add(k)

    # Create or extend table
    existing = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if existing:
        existing_cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        for col in all_cols:
            if col not in existing_cols:
                conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" TEXT')
    else:
        col_defs = ", ".join(f'"{c}" TEXT' for c in all_cols)
        conn.execute(f'CREATE TABLE "{table}" ({col_defs})')

    # Insert
    ph = ", ".join("?" for _ in all_cols)
    col_str = ", ".join(f'"{c}"' for c in all_cols)
    rows = [tuple(r.get(c) for c in all_cols) for r in flat]
    conn.executemany(f'INSERT INTO "{table}" ({col_str}) VALUES ({ph})', rows)
    conn.commit()
    return len(rows)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="./data")
    parser.add_argument("--db",       default="./data/graph.db")
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    db_path  = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if db_path.exists():
        db_path.unlink()
        print(f"Removed existing {db_path}")

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")

    files = sorted(data_dir.glob("*.jsonl")) + sorted(data_dir.glob("*.json"))
    if not files:
        print(f"No JSONL files found in {data_dir}")
        return

    print(f"Found {len(files)} files in {data_dir}\n")

    table_totals: dict[str, int] = {}
    skipped: list[str] = []

    for fp in files:
        first_record = None
        try:
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        first_record = json.loads(line)
                        break
        except Exception:
            pass

        table = resolve_table_name(fp, first_record)
        if table is None:
            skipped.append(fp.name)
            print(f"  [SKIP] {fp.name}  keys={sorted(first_record.keys()) if first_record else 'unreadable'}")
            continue

        count = ingest_file(fp, conn, table)
        if count > 0:
            table_totals[table] = table_totals.get(table, 0) + count
            print(f"  [OK]   {fp.name}  → {table}  ({count} rows)")

    # Summary
    print(f"\n{'─'*60}")
    print("Tables loaded:")
    for tbl, cnt in sorted(table_totals.items()):
        print(f"  {tbl:<46} {cnt:>6} rows")

    if skipped:
        print(f"\nSkipped {len(skipped)} files (no matching signature).")

    # Indexes
    print("\nCreating indexes...")
    indexes = [
        ("billing_document_headers", "billing_document"),
        ("billing_document_items",   "billing_document"),
        ("billing_document_items",   "sales_order"),
        ("sales_order_headers",      "sales_order"),
        ("sales_order_items",        "sales_order"),
        ("outbound_delivery_headers","delivery_document"),
        ("outbound_delivery_items",  "delivery_document"),
        ("outbound_delivery_items",  "sales_order"),
        ("journal_entry_items",      "accounting_document"),
        ("payments",                 "accounting_document"),
        ("product_descriptions",     "product"),
    ]
    for tbl, col in indexes:
        if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
            conn.execute(f'CREATE INDEX IF NOT EXISTS "idx_{tbl}_{col}" ON "{tbl}" ("{col}")')
    conn.commit()

    # Final stats
    print("\nFinal database:")
    for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        cnt = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        print(f"  {t:<46} {cnt:>6} rows")

    conn.close()
    print(f"\n✓ Done — {db_path}")


if __name__ == "__main__":
    main()
