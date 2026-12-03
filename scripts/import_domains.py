#!/usr/bin/env python3
"""
Bulk Domain Importer & Portfolio Populator
Reads a registrar export from an EXTERNAL TSV file (CLI argument), computes
valuations, cleans prices & dates into portfolio.db.

Usage:
    python scripts/import_domains.py <file.tsv>

No personal data is embedded in this script: the rows to
import come exclusively from the external file passed as an argument.
"""

import os
import shutil
import sqlite3
import sys
from datetime import datetime, date

# ---- Full portability: zero hardcoded paths, works on any clean PC ----
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("CRM_DATA_DIR", "").strip() or PROJECT_ROOT
DB_PATH = os.path.join(DATA_DIR, "portfolio.db")
BACKUP_DIR = os.path.join(PROJECT_ROOT, "backups")

USAGE = (
    "Usage: python scripts/import_domains.py <file.tsv>\n"
    "\n"
    "The TSV file (tab-separated) must contain one line per domain:\n"
    "    domain<TAB>registrar<TAB>cost<TAB>qty<TAB>reg_date<TAB>exp_date\n"
    "    e.g. example.com<TAB>namecheap<TAB>$10.18<TAB>4<TAB>13/10/2025<TAB>13/10/2026\n"
    "\n"
    "Dates in DD/MM/YYYY format. If no path is given (or the file is missing),\n"
    "portfolio.db is neither opened nor backed up: the command stops here."
)


def parse_price(raw_price: str) -> float:
    """Parses expressions like '$5 + 10,67 $', '$5,99', '10,98 $' into float"""
    cleaned = raw_price.replace('"', '').replace('$', '').strip()
    if '+' in cleaned:
        parts = cleaned.split('+')
        total = 0.0
        for p in parts:
            p_val = p.replace(',', '.').strip()
            total += float(p_val) if p_val else 0.0
        return round(total, 2)
    cleaned = cleaned.replace(',', '.').strip()
    try:
        return round(float(cleaned), 2)
    except Exception:
        return 10.0


def parse_date_eu(date_str: str) -> str:
    """Converts DD/MM/YYYY to YYYY-MM-DD"""
    date_str = date_str.strip().replace('"', '')
    try:
        dt = datetime.strptime(date_str, "%d/%m/%Y")
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return date.today().isoformat()


def extract_tld(domain_name: str) -> str:
    """Accurately extracts multi-level TLDs (.org.uk, .com, .si, .io, .technology)"""
    parts = domain_name.split('.')
    if len(parts) > 2 and parts[-2].lower() in ('org', 'co', 'com', 'net', 'gov'):
        return f".{parts[-2].lower()}.{parts[-1].lower()}"
    return f".{parts[-1].lower()}" if len(parts) > 1 else ".com"


def normalize_registrar(raw_reg: str) -> str:
    reg = raw_reg.strip().lower()
    if "unstoppable" in reg:
        return "Unstoppable Domains"
    if "namecheap" in reg:
        return "Namecheap"
    if "spaceship" in reg:
        return "Spaceship"
    if "dynadot" in reg:
        return "Dynadot"
    if "porkbun" in reg:
        return "Porkbun"
    if "godaddy" in reg:
        return "GoDaddy"
    return "Other"


def read_tsv_rows(path: str):
    """Reads the external TSV file (one line per domain, 4 to 6 columns).
    An optional header line is ignored."""
    rows = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split('\t') if p.strip()]
            if len(parts) < 4:
                continue
            if parts[0].replace('"', '').strip().lower() == 'domain':
                continue  # optional header
            rows.append(parts)
    return rows


def run_import(tsv_path):
    # 1) TSV path validation BEFORE any contact with portfolio.db
    if not tsv_path:
        print(USAGE)
        return 1
    if not os.path.exists(tsv_path):
        print(f"[ERROR] TSV file not found: {tsv_path}")
        print()
        print(USAGE)
        return 1

    rows = read_tsv_rows(tsv_path)
    if not rows:
        print(f"[ERROR] No importable rows in {tsv_path}")
        print()
        print(USAGE)
        return 1

    if not os.path.exists(DB_PATH):
        print(f"[ERROR] Database not found at {DB_PATH}")
        return 1

    # 2) Pre-import backup in <project root>/backups/ (folder created if missing)
    os.makedirs(BACKUP_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(BACKUP_DIR, f"portfolio_backup_before_bulk_import_{ts}.db")
    shutil.copy2(DB_PATH, backup_path)
    print(f"Backup created at: {backup_path}")

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("PRAGMA foreign_keys = ON;")

    today = date.today()

    inserted_count = 0
    updated_count = 0

    for parts in rows:
        raw_domain = parts[0].replace('"', '').strip()
        domain_name = raw_domain.lower()
        reg_raw = parts[1]
        cost_raw = parts[2]

        # Handle lines where columns might be shifted
        if len(parts) >= 6:
            reg_date_raw = parts[4]
            exp_date_raw = parts[5]
        elif len(parts) == 5:
            reg_date_raw = parts[3]
            exp_date_raw = parts[4]
        else:
            reg_date_raw = parts[-2]
            exp_date_raw = parts[-1]

        registrar = normalize_registrar(reg_raw)
        purchase_cost = parse_price(cost_raw)
        renewal_date = parse_date_eu(reg_date_raw)
        expiration_date = parse_date_eu(exp_date_raw)
        tld = extract_tld(domain_name)
        sld = domain_name.split('.')[0]
        length = len(sld)

        # Days until expiry
        try:
            exp_dt = datetime.strptime(expiration_date, "%Y-%m-%d").date()
            days_left = (exp_dt - today).days
        except Exception:
            days_left = 365

        # Domaining Decision & Pricing Model
        is_drop = days_left < 0
        decision = 'DROP' if is_drop else 'RENEW'
        confidence = 0.25 if is_drop else 0.95

        # Valuation Model based on length, TLD, and category
        if tld in ('.com',):
            if length <= 5:
                buy_now = 2500.0
            elif length <= 7:
                buy_now = 1800.0
            elif length <= 10:
                buy_now = 1400.0
            else:
                buy_now = 900.0
        elif tld in ('.io', '.ai', '.dev'):
            buy_now = 1800.0 if length <= 8 else 1200.0
        elif tld == '.si':
            # Ultra-clean single-word tech keywords
            buy_now = 1200.0
        else:
            buy_now = 800.0

        floor_price = round(buy_now * 0.65, 0)
        min_offer = round(buy_now * 0.40, 0)
        target_price = round(buy_now * 1.30, 0)

        # Category tagging
        category = "Brandable"
        if tld == '.si' or any(tech in domain_name for tech in ('ai', 'gpt', 'seo', 'cloud', 'data', 'os', 'agent', 'gpu', 'code')):
            category = "Tech / AI / System"
        elif any(biz in domain_name for biz in ('roof', 'electrician', 'hvac', 'taxi', 'home', 'store', 'dental', 'fix')):
            category = "Local B2B / Services"
        elif any(med in domain_name for med in ('health', 'bio', 'glucose', 'metabolic', 'med', 'lungs')):
            category = "Health & MedTech"

        cursor.execute("SELECT id FROM domains WHERE domain_name = ?", (domain_name,))
        existing = cursor.fetchone()

        if existing:
            # Update existing domain data without wiping prospects
            cursor.execute("""
                UPDATE domains
                SET registrar = ?,
                    purchase_cost = COALESCE(?, purchase_cost),
                    expiration_date = ?,
                    renewal_date = ?,
                    days_until_expiry = ?,
                    length = ?
                WHERE id = ?
            """, (registrar, purchase_cost, expiration_date, renewal_date, days_left, length, existing[0]))
            updated_count += 1
        else:
            # Insert new domain
            cursor.execute("""
                INSERT INTO domains (
                    domain_name, tld, category, jev_decision, jev_confidence,
                    renewal_cost, buy_now_price, floor_price, min_offer, target_price,
                    purchase_cost, renewal_date, expiration_date, days_until_expiry,
                    length, status, registrar, dns_configured, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Actif', ?, 0, ?)
            """, (
                domain_name, tld, category, decision, confidence,
                11.0 if tld == '.com' else 14.0, buy_now, floor_price, min_offer, target_price,
                purchase_cost, renewal_date, expiration_date, days_left,
                length, registrar, f"Imported asset via bulk registrar upload ({registrar})"
            ))
            inserted_count += 1

    conn.commit()

    # Recalculate portfolio total value
    cursor.execute("SELECT COUNT(*), SUM(buy_now_price) FROM domains WHERE jev_decision = 'RENEW'")
    total_renew_count, total_value = cursor.fetchone()

    conn.close()

    print("=" * 60)
    print("  PORTFOLIO IMPORT SUMMARY")
    print("=" * 60)
    print(f"  Inserted new domains : {inserted_count}")
    print(f"  Updated domains      : {updated_count}")
    print(f"  Total RENEW domains  : {total_renew_count}")
    print(f"  Total Portfolio Value: ${total_value:,.2f}")
    print("=" * 60)
    print("All domains successfully imported into portfolio.db!")

    return 0


if __name__ == '__main__':
    sys.exit(run_import(sys.argv[1] if len(sys.argv) > 1 else None))
