#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests

XERO_TOKEN_URL = "https://identity.xero.com/connect/token"
XERO_BANK_TX_URL = "https://api.xero.com/api.xro/2.0/BankTransactions"
TRUTHY_VALUES = {"YES", "Y", "TRUE", "1", "IMPORT", "APPROVE"}
SKIP_VALUES = {"IGNORE", "NO", "N", "FALSE", "0", "SKIP"}


@dataclass
class TxRow:
    source: str
    row_number: int
    date: str
    amount: float
    description: str
    reference: str
    contact: str
    bank_account_code: str
    line_account_code: str
    tax_type: str
    currency: str
    import_flag: str
    fingerprint: str
    confidence: str
    matched_rule: Optional[str] = None


@dataclass
class ResultRow:
    source: str
    row_number: int
    status: str
    reason: str
    date: Optional[str] = None
    amount: Optional[float] = None
    description: Optional[str] = None
    reference: Optional[str] = None
    contact: Optional[str] = None
    fingerprint: Optional[str] = None
    confidence: Optional[str] = None
    matched_rule: Optional[str] = None
    xero_bank_transaction_id: Optional[str] = None
    response_excerpt: Optional[str] = None


def norm_str(value: Any) -> str:
    if pd.isna(value):
        return ""
    return str(value).strip()


def parse_date(value: Any) -> str:
    if pd.isna(value):
        raise ValueError("Missing date")
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    txt = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(txt, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    dt = pd.to_datetime(txt, dayfirst=True, errors="raise")
    return dt.strftime("%Y-%m-%d")


def truthy(value: Any) -> bool:
    return norm_str(value).upper() in TRUTHY_VALUES


def is_skip(value: Any) -> bool:
    return norm_str(value).upper() in SKIP_VALUES


def load_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def make_fingerprint(date_str: str, amount: float, description: str, reference: str, contact: str) -> str:
    raw = f"{date_str}|{amount:.2f}|{description}|{reference}|{contact}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def trim_text(text: str, max_len: int = 500) -> str:
    return " ".join(text.split())[:max_len]


def init_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS imported_transactions (
            fingerprint TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            xero_bank_transaction_id TEXT,
            reference TEXT,
            amount REAL,
            date TEXT,
            description TEXT,
            contact TEXT
        )
        """
    )
    conn.commit()
    return conn


def fingerprint_exists(conn: sqlite3.Connection, fingerprint: str) -> bool:
    cur = conn.execute("SELECT 1 FROM imported_transactions WHERE fingerprint = ?", (fingerprint,))
    return cur.fetchone() is not None


def record_import(conn: sqlite3.Connection, tx: TxRow, xero_bank_transaction_id: Optional[str]) -> None:
    conn.execute(
        """
        INSERT INTO imported_transactions (
            fingerprint, source, imported_at, xero_bank_transaction_id,
            reference, amount, date, description, contact
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tx.fingerprint,
            tx.source,
            datetime.now().isoformat(timespec="seconds"),
            xero_bank_transaction_id,
            tx.reference,
            tx.amount,
            tx.date,
            tx.description,
            tx.contact,
        ),
    )
    conn.commit()


def refresh_access_token(client_id: str, client_secret: str, refresh_token: str, timeout: int = 30) -> Dict[str, Any]:
    resp = requests.post(
        XERO_TOKEN_URL,
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        auth=(client_id, client_secret),
        headers={"Accept": "application/json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    if "access_token" not in data or "refresh_token" not in data:
        raise RuntimeError("Token refresh response missing access_token or refresh_token")
    return data


def save_tokens(token_file: str, token_data: Dict[str, Any]) -> None:
    with open(token_file, "w", encoding="utf-8") as f:
        json.dump(token_data, f, indent=2)


def create_bank_transactions_batch(
    access_token: str,
    tenant_id: str,
    payloads: List[Dict[str, Any]],
    timeout: int = 30,
    retries: int = 3,
) -> requests.Response:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "xero-tenant-id": tenant_id,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    last_resp = None
    for attempt in range(retries + 1):
        last_resp = requests.post(
            XERO_BANK_TX_URL,
            headers=headers,
            json={"BankTransactions": payloads},
            timeout=timeout,
        )
        if last_resp.status_code != 429 or attempt == retries:
            return last_resp
        time.sleep(2 ** attempt)
    return last_resp


def load_source_file(input_path: str, source_cfg: Dict[str, Any]) -> pd.DataFrame:
    p = Path(input_path)
    if not p.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")
    file_type = source_cfg.get("file_type", "").lower()
    if file_type == "csv":
        return pd.read_csv(p)
    if file_type == "excel":
        return pd.read_excel(p, sheet_name=source_cfg.get("sheet_name", 0))
    raise ValueError(f"Unsupported file_type in config: {file_type}")


def require_columns(df: pd.DataFrame, mapped_cols: Dict[str, str], required_keys: List[str]) -> None:
    missing = [mapped_cols[k] for k in required_keys if mapped_cols.get(k) not in df.columns]
    if missing:
        raise ValueError(f"Missing required columns in file: {', '.join(missing)}")


def contains_hold_keyword(text: str, patterns: List[str]) -> Optional[str]:
    for pattern in patterns:
        if re.search(pattern, text, flags=re.IGNORECASE):
            return pattern
    return None


def classify_hold_reason(values: Dict[str, str], hold_cfg: Dict[str, Any]) -> Optional[str]:
    haystack = " | ".join([
        values.get("description", ""),
        values.get("reference", ""),
        values.get("contact", ""),
        values.get("status", ""),
        values.get("type", ""),
    ])

    status_match = contains_hold_keyword(values.get("status", ""), hold_cfg.get("status_hold_keywords", []))
    if status_match:
        return f"HOLD - status requires review ({status_match})"

    payroll_match = contains_hold_keyword(haystack, hold_cfg.get("payroll_keywords", []))
    if payroll_match:
        return f"HOLD - payroll related ({payroll_match})"

    transfer_match = contains_hold_keyword(haystack, hold_cfg.get("transfer_keywords", []))
    if transfer_match:
        return f"HOLD - probable transfer ({transfer_match})"

    return None


def rule_matches(rule: Dict[str, Any], values: Dict[str, str]) -> bool:
    match = rule.get("match", {})
    for field_name, key in (
        ("description_regex", "description"),
        ("reference_regex", "reference"),
        ("contact_regex", "contact"),
        ("status_regex", "status"),
        ("type_regex", "type"),
    ):
        pattern = match.get(field_name)
        if pattern and not re.search(pattern, values.get(key, ""), flags=re.IGNORECASE):
            return False
    return True


def apply_rules(values: Dict[str, str], rules: List[Dict[str, Any]]) -> Tuple[Dict[str, str], Optional[str]]:
    updated = dict(values)
    matched_rule = None
    for rule in rules:
        if rule_matches(rule, updated):
            matched_rule = rule.get("name") or matched_rule
            for k, v in rule.get("set", {}).items():
                updated[k] = v
    return updated, matched_rule


def calculate_confidence(values: Dict[str, str], matched_rule: Optional[str]) -> str:
    score = 0
    if matched_rule:
        score += 2
    if values.get("contact"):
        score += 1
    if values.get("line_account_code"):
        score += 1
    if values.get("tax_type"):
        score += 1
    if values.get("reference"):
        score += 1
    if score >= 5:
        return "high"
    if score >= 3:
        return "medium"
    return "low"


def build_paypal_working_file(df: pd.DataFrame, output_path: str) -> str:
    required = [
        "Date", "Name", "Type", "Status", "Currency", "Gross", "Transaction ID", "Reference Txn ID"
    ]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"PayPal raw file missing columns: {', '.join(missing)}")

    out = df.copy()
    out["Description"] = out.apply(
        lambda r: " - ".join([x for x in [norm_str(r.get("Type")), norm_str(r.get("Name"))] if x]),
        axis=1,
    )

    # Add working columns if not present
    defaults = {
        "ContactName": out.get("Name", ""),
        "Reference": out.get("Transaction ID", ""),
        "BankAccountCode": "",
        "LineAccountCode": "",
        "TaxType": "",
        "ImportFlag": "",
        "Decision": "",
        "HoldReason": "",
        "ReviewNotes": "",
    }
    for col, default in defaults.items():
        if col not in out.columns:
            out[col] = default

    out.to_csv(output_path, index=False)
    return output_path


def build_tx_row(
    source_name: str,
    row_number: int,
    row: pd.Series,
    mapped_cols: Dict[str, str],
    rules: List[Dict[str, Any]],
    hold_cfg: Dict[str, Any],
    default_currency: str,
) -> Tuple[Optional[TxRow], Optional[str]]:
    raw = {
        "date": parse_date(row[mapped_cols["date"]]),
        "amount": float(row[mapped_cols["amount"]]),
        "description": norm_str(row[mapped_cols["description"]]),
        "reference": norm_str(row[mapped_cols["reference"]]),
        "contact": norm_str(row[mapped_cols["contact"]]),
        "bank_account_code": norm_str(row.get(mapped_cols["bank_account_code"], "")),
        "line_account_code": norm_str(row.get(mapped_cols["line_account_code"], "")),
        "tax_type": norm_str(row.get(mapped_cols["tax_type"], "")),
        "currency": norm_str(row.get(mapped_cols["currency"], "")) or default_currency,
        "import_flag": norm_str(row.get(mapped_cols["import_flag"], "")),
        "status": norm_str(row.get(mapped_cols.get("status", ""), "")) if mapped_cols.get("status") else "",
        "type": norm_str(row.get(mapped_cols.get("type", ""), "")) if mapped_cols.get("type") else "",
    }

    raw, matched_rule = apply_rules(raw, rules)

    hold_reason = classify_hold_reason(raw, hold_cfg)
    if hold_reason:
        return None, hold_reason

    if raw["amount"] == 0:
        raise ValueError("Amount cannot be zero")
    if not raw["description"]:
        raise ValueError("Description is required")
    if not raw["contact"]:
        raise ValueError("Contact is required")
    if not raw["bank_account_code"]:
        raise ValueError("Bank account code is required")
    if not raw["line_account_code"]:
        raise ValueError("Line account code is required")

    fingerprint = make_fingerprint(raw["date"], raw["amount"], raw["description"], raw["reference"], raw["contact"])
    confidence = calculate_confidence(raw, matched_rule)

    tx = TxRow(
        source=source_name,
        row_number=row_number,
        date=raw["date"],
        amount=raw["amount"],
        description=raw["description"],
        reference=raw["reference"] or f"IMPORT-{fingerprint}",
        contact=raw["contact"],
        bank_account_code=raw["bank_account_code"],
        line_account_code=raw["line_account_code"],
        tax_type=raw["tax_type"],
        currency=raw["currency"],
        import_flag=raw["import_flag"],
        fingerprint=fingerprint,
        confidence=confidence,
        matched_rule=matched_rule,
    )
    return tx, None


def build_xero_payload(tx: TxRow) -> Dict[str, Any]:
    tx_type = "RECEIVE" if tx.amount > 0 else "SPEND"
    line_amount = abs(tx.amount)

    line_item = {
        "Description": tx.description,
        "Quantity": 1.0,
        "UnitAmount": round(line_amount, 2),
        "AccountCode": tx.line_account_code,
    }
    if tx.tax_type:
        line_item["TaxType"] = tx.tax_type

    payload = {
        "Type": tx_type,
        "Contact": {"Name": tx.contact},
        "Date": tx.date,
        "BankAccount": {"Code": tx.bank_account_code},
        "Reference": tx.reference,
        "LineItems": [line_item],
        "IsReconciled": False,
    }
    if tx.currency:
        payload["CurrencyCode"] = tx.currency
    return payload


def write_reports(results: List[ResultRow], report_dir: str) -> Tuple[str, str, str]:
    Path(report_dir).mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = os.path.join(report_dir, f"run_report_{ts}.json")
    csv_path = os.path.join(report_dir, f"run_report_{ts}.csv")
    txt_path = os.path.join(report_dir, f"run_report_{ts}.txt")

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump([asdict(r) for r in results], f, indent=2)

    fieldnames = [
        "source", "row_number", "status", "reason", "date", "amount",
        "description", "reference", "contact", "fingerprint", "confidence",
        "matched_rule", "xero_bank_transaction_id", "response_excerpt"
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            writer.writerow(asdict(r))

    success_count = sum(1 for r in results if r.status == "success")
    dry_count = sum(1 for r in results if r.status == "dry_run")
    hold_count = sum(1 for r in results if r.status == "hold")
    ignore_count = sum(1 for r in results if r.status == "ignored")
    fail_count = sum(1 for r in results if r.status == "failed")

    summary = (
        "Run summary\n"
        + "-" * 60 + "\n"
        + f"Successful:   {success_count}\n"
        + f"Dry run:      {dry_count}\n"
        + f"Held:         {hold_count}\n"
        + f"Ignored:      {ignore_count}\n"
        + f"Failed:       {fail_count}\n"
        + f"JSON report:  {json_path}\n"
        + f"CSV report:   {csv_path}\n"
    )
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(summary)

    return json_path, csv_path, txt_path


def maybe_archive_file(enabled: bool, archive_dir: str, input_path: str) -> None:
    if not enabled:
        return
    src = Path(input_path)
    if not src.exists():
        return
    Path(archive_dir).mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = Path(archive_dir) / f"{src.stem}_{ts}{src.suffix}"
    shutil.copy2(src, dst)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Prepare and import flagged CSV/Excel transactions into Xero.")
    parser.add_argument("--config", required=True, help="Path to config.json")
    parser.add_argument("--source", required=True, help="Source key from config.json, e.g. paypal_raw or bank")
    parser.add_argument("--input", required=True, help="Input CSV/XLSX file")
    parser.add_argument("--prepare", action="store_true", help="Create a working CSV from a raw export")
    parser.add_argument("--prepare-output", default="prepared_working_file.csv", help="Where to write the prepared working CSV")
    parser.add_argument("--dry-run", action="store_true", help="Validate only, do not send to Xero")
    parser.add_argument("--apply", action="store_true", help="Send approved rows to Xero")
    parser.add_argument("--report-dir", default="reports", help="Where to write reports")
    parser.add_argument("--timeout", type=int, default=30, help="HTTP timeout in seconds")
    parser.add_argument("--batch-size", type=int, default=25, help="Batch size for Xero API requests")
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if not args.prepare and not args.dry_run and not args.apply:
        print("Choose one of --prepare, --dry-run, or --apply", file=sys.stderr)
        return 1
    if args.prepare and (args.dry_run or args.apply):
        print("--prepare cannot be combined with --dry-run or --apply", file=sys.stderr)
        return 1

    try:
        cfg = load_json(args.config)
        source_cfg = cfg["sources"][args.source]
        xero_cfg = cfg["xero"]
        rules = cfg.get("rules", [])
        hold_cfg = cfg.get("holds", {})
        default_currency = cfg.get("default_currency", "AUD")
        duplicate_check = bool(cfg.get("duplicate_check", True))
        db_path = cfg.get("sqlite_db", "xero_importer.db")
        archive_processed_files = bool(cfg.get("archive_processed_files", False))
        archive_dir = cfg.get("archive_dir", "processed")
    except Exception as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 1

    try:
        df = load_source_file(args.input, source_cfg)
    except Exception as e:
        print(f"Input error: {e}", file=sys.stderr)
        return 1

    if args.prepare:
        if args.source != "paypal_raw":
            print("--prepare is currently implemented for source=paypal_raw", file=sys.stderr)
            return 1
        try:
            output = build_paypal_working_file(df, args.prepare_output)
            print(f"Prepared working file written to {output}")
            return 0
        except Exception as e:
            print(f"Prepare error: {e}", file=sys.stderr)
            return 1

    conn = init_db(db_path)

    try:
        mapped_cols = source_cfg["columns"]
        required_keys = ["date", "amount", "description", "reference", "contact", "currency", "import_flag"]
        require_columns(df, mapped_cols, required_keys)
    except Exception as e:
        print(f"Input mapping error: {e}", file=sys.stderr)
        return 1

    access_token = None
    if args.apply:
        try:
            token_data = refresh_access_token(
                xero_cfg["client_id"],
                xero_cfg["client_secret"],
                xero_cfg["refresh_token"],
                timeout=args.timeout,
            )
            access_token = token_data["access_token"]
            save_tokens(xero_cfg.get("token_file", "xero_tokens.json"), token_data)
        except Exception as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return 1

    results: List[ResultRow] = []
    approved_txs: List[TxRow] = []

    for idx, row in df.iterrows():
        row_number = idx + 2
        flag_value = norm_str(row.get(mapped_cols["import_flag"], ""))

        if is_skip(flag_value):
            results.append(ResultRow(source=args.source, row_number=row_number, status="ignored", reason="Marked to ignore"))
            continue

        try:
            tx, hold_reason = build_tx_row(
                source_name=args.source,
                row_number=row_number,
                row=row,
                mapped_cols=mapped_cols,
                rules=rules,
                hold_cfg=hold_cfg,
                default_currency=default_currency,
            )

            if hold_reason:
                results.append(ResultRow(
                    source=args.source,
                    row_number=row_number,
                    status="hold",
                    reason=hold_reason,
                    date=parse_date(row[mapped_cols["date"]]),
                    amount=float(row[mapped_cols["amount"]]),
                    description=norm_str(row[mapped_cols["description"]]),
                    reference=norm_str(row[mapped_cols["reference"]]),
                    contact=norm_str(row[mapped_cols["contact"]]),
                ))
                continue

            if tx is None:
                results.append(ResultRow(source=args.source, row_number=row_number, status="hold", reason="Held by classification"))
                continue

            if duplicate_check and fingerprint_exists(conn, tx.fingerprint):
                results.append(ResultRow(
                    source=tx.source,
                    row_number=tx.row_number,
                    status="ignored",
                    reason="Duplicate fingerprint already imported",
                    date=tx.date,
                    amount=tx.amount,
                    description=tx.description,
                    reference=tx.reference,
                    contact=tx.contact,
                    fingerprint=tx.fingerprint,
                    confidence=tx.confidence,
                    matched_rule=tx.matched_rule,
                ))
                continue

            if not truthy(flag_value):
                results.append(ResultRow(
                    source=tx.source,
                    row_number=tx.row_number,
                    status="hold",
                    reason="Import flag not approved",
                    date=tx.date,
                    amount=tx.amount,
                    description=tx.description,
                    reference=tx.reference,
                    contact=tx.contact,
                    fingerprint=tx.fingerprint,
                    confidence=tx.confidence,
                    matched_rule=tx.matched_rule,
                ))
                continue

            if args.dry_run:
                results.append(ResultRow(
                    source=tx.source,
                    row_number=tx.row_number,
                    status="dry_run",
                    reason="Validated only, not sent to Xero",
                    date=tx.date,
                    amount=tx.amount,
                    description=tx.description,
                    reference=tx.reference,
                    contact=tx.contact,
                    fingerprint=tx.fingerprint,
                    confidence=tx.confidence,
                    matched_rule=tx.matched_rule,
                ))
            else:
                approved_txs.append(tx)

        except Exception as e:
            results.append(ResultRow(source=args.source, row_number=row_number, status="failed", reason=str(e)))

    if args.apply and approved_txs:
        for i in range(0, len(approved_txs), args.batch_size):
            batch = approved_txs[i:i + args.batch_size]
            payloads = [build_xero_payload(tx) for tx in batch]
            resp = create_bank_transactions_batch(
                access_token=access_token,
                tenant_id=xero_cfg["tenant_id"],
                payloads=payloads,
                timeout=args.timeout,
            )

            if resp.ok:
                body = resp.json()
                returned = body.get("BankTransactions", [])
                for tx, created in zip(batch, returned):
                    bank_tx_id = created.get("BankTransactionID")
                    record_import(conn, tx, bank_tx_id)
                    results.append(ResultRow(
                        source=tx.source,
                        row_number=tx.row_number,
                        status="success",
                        reason="Created in Xero",
                        date=tx.date,
                        amount=tx.amount,
                        description=tx.description,
                        reference=tx.reference,
                        contact=tx.contact,
                        fingerprint=tx.fingerprint,
                        confidence=tx.confidence,
                        matched_rule=tx.matched_rule,
                        xero_bank_transaction_id=bank_tx_id,
                    ))
            else:
                error_text = trim_text(resp.text)
                for tx in batch:
                    results.append(ResultRow(
                        source=tx.source,
                        row_number=tx.row_number,
                        status="failed",
                        reason=f"HTTP {resp.status_code}",
                        date=tx.date,
                        amount=tx.amount,
                        description=tx.description,
                        reference=tx.reference,
                        contact=tx.contact,
                        fingerprint=tx.fingerprint,
                        confidence=tx.confidence,
                        matched_rule=tx.matched_rule,
                        response_excerpt=error_text,
                    ))

    json_report, csv_report, txt_report = write_reports(results, args.report_dir)
    maybe_archive_file(archive_processed_files and args.apply, archive_dir, args.input)

    success_count = sum(1 for r in results if r.status == "success")
    dry_count = sum(1 for r in results if r.status == "dry_run")
    hold_count = sum(1 for r in results if r.status == "hold")
    ignore_count = sum(1 for r in results if r.status == "ignored")
    fail_count = sum(1 for r in results if r.status == "failed")

    print("\nRun summary")
    print("-" * 60)
    print(f"Source:       {args.source}")
    print(f"Input:        {args.input}")
    print(f"Successful:   {success_count}")
    print(f"Dry run:      {dry_count}")
    print(f"Held:         {hold_count}")
    print(f"Ignored:      {ignore_count}")
    print(f"Failed:       {fail_count}")
    print(f"JSON report:  {json_report}")
    print(f"CSV report:   {csv_report}")
    print(f"TXT report:   {txt_report}")

    return 0 if fail_count == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
