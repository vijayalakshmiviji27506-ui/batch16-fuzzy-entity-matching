
Matches messy supplier names on invoices to an approved master vendor list using regex cleaning and rapidfuzz, then loads confident matches into PostgreSQL.

## Setup
1. Copy `config/settings.example.ini` to `config/settings.ini` and set the database password.
2. Install packages: `pip install -r requirements.txt`

## Run
```
python src/standardize_vendors.py
```

## How it works
- Vendor names are cleaned with regular expressions (case, abbreviations, legal suffixes, punctuation).
- Exact matches score 100; the rest are scored with rapidfuzz `token_sort_ratio`.
- Score >= 85.0: loaded into `stg_standardized_vendor_invoices`.
- Score < 85.0: written to `output/manual_review_vendors.csv` for review.

## Output
- Database table with 6 matched invoices.
- `output/manual_review_vendors.csv` with 2 invoices (created on each run).
- A timestamped log file in `logs/`.

The table is truncated before each load, so re-running creates no duplicates.