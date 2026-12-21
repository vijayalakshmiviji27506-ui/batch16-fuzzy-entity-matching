############################################################
# Script Name: standardize_vendors.py
#
# Objective:
# Standardize messy supplier names on invoices. Clean each
# name with regular expressions, score it against the approved
# master vendor list with rapidfuzz, load high-confidence
# matches into stg_standardized_vendor_invoices, and send
# unmatched or doubtful records to a manual review CSV.
#
# Created by : Vijayalakshmi R
# Created Date: 21/12/26
#
# Modified by:
# Modified date:
#
# Comments:
#
############################################################
# Pseudocode:
# START
# Step 1:  Import the required Python libraries.
# Step 2:  Read the settings from config/settings.ini.
# Step 3:  Set up logging to the console and a log file.
# Step 4:  Create the PostgreSQL engine and connect to it.
# Step 5:  Run the SQL file to create the staging table.
# Step 6:  Read the master vendor list and the raw invoices.
# Step 7:  Normalize every vendor name with regular
#          expressions.
# Step 8:  Find the best master match for each invoice
#          (EXACT or FUZZY) and score it.
# Step 9:  Route each record by the threshold: auto-match
#          or manual review.
# Step 10: Save the review CSV, load the table in one
#          transaction, log the summary, close the connection.
#
# END
############################################################
"""Fuzzy Vendor Standardization."""


# ----------------------------------------------------------
# Step 1: Import the required Python libraries
# ----------------------------------------------------------
import configparser                              # reads settings.ini (DB details, paths, threshold)
import logging                                   # writes messages to console and log file (instead of print)
import re                                        # regular expressions, used to clean vendor names
import sys                                       # used at the end to return an exit code (0 = success, 1 = failure)
from datetime import datetime                    # current date/time for log messages and the log file name
from pathlib import Path                         # clean file paths that work on Windows, Mac and Linux


import pandas as pd                              # reads CSV files, holds records as a table, loads the database
from rapidfuzz import fuzz, process              # fuzz = similarity scorers; process = find the best match in a list
from sqlalchemy import create_engine, text as sql_text   # create_engine = DB connection; sql_text = raw SQL command
from sqlalchemy.engine import URL                # builds the DB address safely (handles special characters in passwords)


# This file is in src/, so .parent.parent goes up two levels to the project root
BASE_DIR = Path(__file__).resolve().parent.parent

# Full path of the settings file: <project root>/config/settings.ini
CONFIG_FILE = BASE_DIR / "config" / "settings.ini"
# A named logger; we use it to write log messages
logger = logging.getLogger("vendor_matcher")
# Abbreviations to expand BEFORE the legal suffixes are removed
ABBREVIATIONS = {
    r"\bpharma\b": "pharmaceuticals",
    r"\bres\b": "research",
}


# Legal entity words to remove; \b (word boundary) stops "ag" being removed from inside "diagnostics"
LEGAL_SUFFIXES = r"\b(pvt|private|ltd|limited|inc|incorporated|llc|llp|corp|corporation|ag|gmbh)\b"


# Column order for the manual review file
REVIEW_COLUMNS = ["invoice_id", "raw_vendor_name", "candidate_vendor_id", "candidate_vendor_name",
                  "similarity_score", "match_method", "invoice_amount_usd", "invoice_date"]




# ==========================================================
# PART A: Configuration, Logging & Schema Initialization
# (Steps 2 to 5)
# ==========================================================
# ==========================================================
# Step 2: Read the settings
# ==========================================================
def load_config():
    """Read config/settings.ini."""
    # interpolation=None means "%" characters in passwords are read as plain text
    config = configparser.ConfigParser(interpolation=None)


    # config.read() returns an empty list if the file was not found
    if not config.read(CONFIG_FILE, encoding="utf-8"):
        # Stop with a clear message showing the missing path
        raise FileNotFoundError(f"Config file not found: {CONFIG_FILE}")


    # Give the loaded settings back to the caller
    return config




# ==========================================================
# Step 3a: Make sure the logs and output folders exist
# ==========================================================
def ensure_directories(paths):
    """Create the logs/ and output/ folders before anything is written."""
    for key in ("log_file", "manual_review_csv"):
        # parent = the folder part of the path; parents/exist_ok make this safe to run every time
        (BASE_DIR / paths[key]).parent.mkdir(parents=True, exist_ok=True)




# ==========================================================
# Step 3: Set up logging
# ==========================================================
def setup_logging(log_file):
    """Send log messages to the console and a timestamped log file."""
    # Create the logs folder if it doesn't exist (no error if it does)
    log_file.parent.mkdir(parents=True, exist_ok=True)


    # Timestamp like 20261221_201800 so each run gets its own log file
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")


    # File name = name from settings.ini + timestamp + .log
    # Example: fuzzy_matching_20261221_201800.log
    log_file = log_file.with_name(f"{log_file.stem}_{stamp}{log_file.suffix}")


    logging.basicConfig(
        level=logging.INFO,                                         # record INFO, WARNING and ERROR messages
        format="%(asctime)s | %(levelname)s | %(message)s",         # line layout: time | level | message
        datefmt="%d/%m/%Y %H:%M:%S",                                # time layout: day/month/year hour:min:sec
        handlers=[logging.FileHandler(log_file, encoding="utf-8"),  # send messages to the log file...
                  logging.StreamHandler()],                         # ...and to the console screen
    )


    # Return the final log file path so main() can mention it
    return log_file




def now():
    """Current date and time as text for the start and end log lines."""
    return datetime.now().strftime("%d/%m/%Y %H:%M:%S")




# ==========================================================
# Step 4: Create the PostgreSQL engine
# ==========================================================
def get_engine(config):
    """Create the SQLAlchemy engine for PostgreSQL."""
    db = config["database"]                  # pick the [database] section of settings.ini


    url = URL.create(
        "postgresql+psycopg2",               # database type + driver
        username=db["user"],                 # DB username
        password=db["password"],             # DB password
        host=db["host"],                     # server location (localhost = your own computer)
        port=db.getint("port"),              # port number; getint turns "5432" into 5432
        database=db["dbname"],               # database name
    )


    # The engine is the object that manages DB connections
    return create_engine(url)

# ==========================================================
# Step 5: Schema initialization
# ==========================================================
def init_schema(engine, sql_file):
    """Run the SQL file so the staging table exists."""
    # begin() opens a transaction: all changes are saved together, or undone on error
    with engine.begin() as conn:
        # Read the whole SQL file as text and run it on the database
        conn.exec_driver_sql(sql_file.read_text(encoding="utf-8"))


    # %s is replaced by the file name
    logger.info("Successfully executed SQL script: %s", sql_file.name)

# ==========================================================
# PART B: Regex Normalization Architecture (normalize_vendor_name)
# (Step 7)
# ==========================================================
# ==========================================================
# Step 7: Regex normalization
# ==========================================================
def normalize_vendor_name(text: str) -> str:
    """Clean a vendor name so that different spellings of one company look alike."""
    # 1. Lowercase and trim the ends ("or ''" protects against empty values)
    text = (text or "").lower().strip()

    # 2. Expand abbreviations: "pharma" -> "pharmaceuticals", "res" -> "research"
    for pattern, replacement in ABBREVIATIONS.items():
        text = re.sub(pattern, replacement, text)
    # 3. Remove legal entity words such as pvt, ltd, inc, gmbh
    text = re.sub(LEGAL_SUFFIXES, " ", text)
    # 4. Replace punctuation and other symbols with a space
    text = re.sub(r"[^a-z0-9\s]", " ", text)

    # 5. Collapse repeated spaces into one and trim the ends
    return re.sub(r"\s+", " ", text).strip()
# ==========================================================
# PART C: Fuzzy Matching Engine & Threshold Routing
# (Steps 6, 8 and 9)
# ==========================================================
# ==========================================================
# Step 6: Read the master vendor list
# ==========================================================
def load_master(csv_file):
    """Return {normalized master name: (vendor_id, vendor_name)}."""
    # dtype=str keeps every value as text; utf-8-sig ignores a hidden Excel marker at the file start
    df = pd.read_csv(csv_file, dtype=str, encoding="utf-8-sig").fillna("")
    lookup = {}


    for row in df.itertuples(index=False):
        # The master names go through the SAME cleaning as the invoice names
        key = normalize_vendor_name(row.vendor_name)
        if key and key not in lookup:                # keep the first one if two names clean to the same text
            lookup[key] = (row.vendor_id.strip(), row.vendor_name.strip())


    return lookup

# ==========================================================
# Step 8: Find the best master match for each invoice
# ==========================================================
def find_match(clean_name, lookup):
    """Return (vendor_id, vendor_name, score, method) for one cleaned name."""
    # Identical to a cleaned master name: perfect score, no fuzzy search needed
    if clean_name in lookup:
        vendor_id, vendor_name = lookup[clean_name]
        return vendor_id, vendor_name, 100.0, "EXACT"


    # Otherwise score the name against every master name and keep the best one
    # token_sort_ratio sorts the words first, so "biolabs nordic" matches "nordic biolabs"
    result = process.extractOne(clean_name, list(lookup.keys()), scorer=fuzz.token_sort_ratio)


    # extractOne gives None when there is nothing to compare with
    if result is None:
        return "", "", 0.0, "FUZZY"


    best_name, score, _ = result                     # (matched text, score, position in the list)
    vendor_id, vendor_name = lookup[best_name]
    return vendor_id, vendor_name, round(float(score), 2), "FUZZY"
def score_invoices(invoices, lookup):
    """Attach the best match and score to every valid invoice row."""
    scored = []
    for row in invoices.itertuples(index=False):
        invoice_id = row.invoice_id.strip()
        # errors="coerce" gives NaN/NaT instead of crashing on bad values
        amount = pd.to_numeric(row.invoice_amount_usd, errors="coerce")
        invoice_date = pd.to_datetime(row.invoice_date, errors="coerce")
        # The database needs these three values, so a row without them cannot be used
        if not invoice_id or pd.isna(amount) or pd.isna(invoice_date):
            logger.warning("Skipped invoice %s: missing id, amount or date", invoice_id or "missing")
            continue
        vendor_id, vendor_name, score, method = find_match(row.clean_name, lookup)
        scored.append({
            "invoice_id": invoice_id,
            "raw_vendor_name": row.raw_vendor_name.strip(),
            "vendor_id": vendor_id,
            "vendor_name": vendor_name,
            "similarity_score": score,
            "match_method": method,
            "invoice_amount_usd": round(float(amount), 2),
            "invoice_date": invoice_date.date(),
        })


    return scored
# ==========================================================
# Step 9: Threshold routing
# ==========================================================
def route_records(scored, threshold):
    """Split records into auto-matched and manual review."""
    matched, review = [], []


    for rec in scored:
        if rec["similarity_score"] >= threshold:     # confident enough: load into the database
            matched.append({
                "invoice_id": rec["invoice_id"],
                "raw_vendor_name": rec["raw_vendor_name"],
                "matched_vendor_id": rec["vendor_id"],
                "matched_vendor_name": rec["vendor_name"],
                "similarity_score": rec["similarity_score"],
                "match_method": rec["match_method"],
                "invoice_amount_usd": rec["invoice_amount_usd"],
                "invoice_date": rec["invoice_date"],
            })
        else:                                        # not sure: a person must check it
            review.append({
                "invoice_id": rec["invoice_id"],
                "raw_vendor_name": rec["raw_vendor_name"],
                "candidate_vendor_id": rec["vendor_id"],
                "candidate_vendor_name": rec["vendor_name"],
                "similarity_score": rec["similarity_score"],
                "match_method": "REJECTED",
                "invoice_amount_usd": rec["invoice_amount_usd"],
                "invoice_date": rec["invoice_date"],
            })


    return matched, review
# ==========================================================
# PART D: Persistence, Review Queue Export & Delivery
# (Step 10)
# ==========================================================
# ==========================================================
# Step 10: Review CSV export and transactional idempotent load
# ==========================================================
def save_results(engine, matched, review, review_csv):
    """Write the manual review CSV, then truncate and load the staging table."""
    # Create the output folder if needed, then write the review file without pandas' row numbers
    review_csv.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(review, columns=REVIEW_COLUMNS).to_csv(review_csv, index=False, float_format="%.2f")
    logger.info("Manual review file written: %s", review_csv.name)


    df = pd.DataFrame(matched)
    if not df.empty:
        # invoice_id is the primary key, so keep only the first row for each invoice
        df = df.drop_duplicates(subset=["invoice_id"], keep="first")

    # ONE transaction: if the insert fails, the truncate is undone too
    with engine.begin() as conn:
        # Empty the table so re-running never creates duplicates
        conn.execute(sql_text("TRUNCATE TABLE stg_standardized_vendor_invoices"))
        if not df.empty:
            # Same transaction connection; append = add to the existing table
            df.to_sql("stg_standardized_vendor_invoices", con=conn, if_exists="append", index=False)


    return df
# ==========================================================
# Main program: runs the steps in order
# ==========================================================
def main():
    # Step 2: Read the settings
    config = load_config()
    paths = config["paths"]                         # the [paths] section


    # Step 3: Make sure the folders exist, then set up logging
    ensure_directories(paths)
    log_file = setup_logging(BASE_DIR / paths["log_file"])
    script = Path(__file__).name                    # this script's file name for log messages


    # Log start time and the already-completed steps 1-3
    logger.info("%s started at %s", script, now())
    logger.info("Log file: %s", log_file.name)
    logger.info("step_1: Importing the required Python libraries completed.")
    logger.info("step_2: Reading the configuration file completed.")
    logger.info("step_3: Configuring logging completed.")


    engine = None                                   # so "finally" can check if an engine was created
    try:                                            # any unexpected error below jumps to "except"
        # ---- Step 4: connect ----
        logger.info("step_4: Connecting to PostgreSQL started.")
        db = config["database"]
        # Log connection details (password is deliberately NOT logged)
        logger.info("Database: %s on %s:%s as user %s", db["dbname"], db["host"], db["port"], db["user"])
        engine = get_engine(config)
        with engine.connect():                      # test connection; closes automatically
            logger.info("Database connection established.")
        logger.info("step_4 completed successfully.")


        # ---- Step 5: create the table ----
        sql_file = BASE_DIR / paths["sql_init_file"]    # full path of the SQL file
        logger.info("step_5: Executing %s started.", sql_file.name)
        init_schema(engine, sql_file)               # run the SQL to create the table
        logger.info("step_5 completed successfully.")


        # ---- Step 6: read the two CSV files ----
        logger.info("step_6: Reading the master vendor list and raw invoices started.")
        lookup = load_master(BASE_DIR / paths["master_vendors_csv"])
        invoices = pd.read_csv(BASE_DIR / paths["raw_invoices_csv"], dtype=str, encoding="utf-8-sig").fillna("")
        if not lookup or invoices.empty:            # nothing to work with: stop, database untouched
            logger.error("Master vendor list or invoice file is empty; table left unchanged")
            return 1
        logger.info("Master vendors loaded: %d | Raw invoices read: %d", len(lookup), len(invoices))
        logger.info("step_6 completed successfully.")


        # ---- Step 7: normalize the names ----
        logger.info("step_7: Normalizing vendor names with regular expressions started.")
        invoices["clean_name"] = invoices["raw_vendor_name"].map(normalize_vendor_name)
        logger.info("step_7 completed successfully.")


        # ---- Step 8: match and score ----
        logger.info("step_8: Scoring similarity against the master list started.")
        scored = score_invoices(invoices, lookup)
        logger.info("step_8 completed successfully.")


        # ---- Step 9: route by threshold ----
        threshold = config.getfloat("matching", "auto_match_threshold")
        logger.info("step_9: Routing records with threshold %.1f started.", threshold)
        matched, review = route_records(scored, threshold)
        logger.info("step_9 completed successfully.")


        # ---- Step 10: save and summary ----
        logger.info("step_10: Saving results and writing the summary started.")
        df = save_results(engine, matched, review, BASE_DIR / paths["manual_review_csv"])
        exact = int((df["match_method"] == "EXACT").sum()) if not df.empty else 0
        fuzzy = len(df) - exact
        # Expected: 8 processed | 3 exact | 3 fuzzy | 2 manual review
        logger.info("Invoices processed: %d | Exact matches: %d | Fuzzy auto-matches: %d | Manual review: %d",
                    len(scored), exact, fuzzy, len(review))
        logger.info("step_10 completed successfully.")
        return 0                                    # 0 = success


    except Exception:                               # catch any unexpected error
        logger.exception("Vendor standardization failed")   # log message plus full error details
        return 1                                    # 1 = failure


    finally:                                        # always runs, success or failure
        if engine is not None:                      # only if an engine was actually created
            engine.dispose()                        # release all DB connections
            logger.info("Database connection resources released.")
        logger.info("%s completed at %s", script, now())    # log end time

# Runs only when you start this file directly (python standardize_vendors.py),
# not when another file imports it
if __name__ == "__main__":
    sys.exit(main())                                # pass 0 or 1 to the operating system as exit code
    # End of script
