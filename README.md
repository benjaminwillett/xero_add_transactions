# Xero Importer - PayPal Ready Version

This package is set up for two workflows:

1. **Prepare a raw PayPal CSV export** into a working CSV with the extra columns your bookkeeper needs.
2. **Dry-run or apply imports** from that working CSV into Xero as **Spend Money** or **Receive Money** bank transactions.

## Important boundary

This tool creates **BankTransactions** in Xero:

- negative amount = `SPEND`
- positive amount = `RECEIVE`

It does **not** perform bank statement reconciliation.

## What is included

- `xero_importer.py`
- `config.sample.json`
- `requirements.txt`
- this README

## Install

```bash
pip install -r requirements.txt
cp config.sample.json config.json
```

Then edit `config.json` and add your real Xero credentials.

## PayPal workflow

### Step 1: Prepare the raw PayPal CSV

Use your raw export, like the one with columns such as:

- Date
- Name
- Type
- Status
- Gross
- Transaction ID
- Reference Txn ID

Run:

```bash
python xero_importer.py \
  --config config.json \
  --source paypal_raw \
  --input Download.CSV \
  --prepare \
  --prepare-output paypal_working.csv
```

This writes `paypal_working.csv` with these added columns:

- `Description`
- `ContactName`
- `Reference`
- `BankAccountCode`
- `LineAccountCode`
- `TaxType`
- `ImportFlag`
- `Decision`
- `HoldReason`
- `ReviewNotes`

### Step 2: Fill in the working columns

For each row you want to import, fill in:

- `BankAccountCode`
- `LineAccountCode`
- `TaxType`
- `ImportFlag` = `YES`

Leave rows blank or put `NO` / `IGNORE` for rows you do not want imported.

## Hold rules already included

The importer will automatically **hold** rows that look like:

### Transfers

- transfer
- transferred
- sweep
- internal
- offset
- clearing
- paypal withdrawal
- credit card payment
- transfer to paypal account

### Payroll

- Ben Pay
- Ben-Pay
- Ben_Pay
- BenPayroll
- Ben Payroll
- wages
- salary
- super
- PAYG
- Employment Hero
- Xero Payroll
- Deputy
- STP

### Statuses needing review

- Pending
- Failed
- Denied
- Reversed

## Dry run the working file

```bash
python xero_importer.py \
  --config config.json \
  --source paypal_working \
  --input paypal_working.csv \
  --dry-run
```

## Apply the working file

```bash
python xero_importer.py \
  --config config.json \
  --source paypal_working \
  --input paypal_working.csv \
  --apply
```

## Reports

Every run writes:

- JSON report
- CSV report
- TXT summary

These go into `reports/` by default.

## Duplicate protection

The script stores imported fingerprints in SQLite:

- default DB file: `xero_importer.db`

That prevents duplicate imports on reruns.

## Notes

- Do a dry run first.
- This tool is designed to reduce manual entry, not replace bookkeeping judgment.
- Transfers and payroll are intentionally held out of auto-import.
