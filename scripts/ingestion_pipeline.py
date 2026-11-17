# -*- coding: utf-8 -*-
"""Ingestion_Pipeline.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 1: build a clean 10-K filings INDEX (not content).

This index is the spine both downstream paths hang off:
  Path A (qualitative) -> doc_url -> 10-K HTML -> chunks -> vector DB
  Path B (quantitative) -> cik    -> companyfacts XBRL   -> SQL

Writes : filings_10k_10yr.csv   one 10-K per company-year (Path A's documents)

Colab: runs top-to-bottom, no local files required. Set DATA_DIR to a Google Drive
folder so the outputs survive a runtime reset.
"""

"""## 0. Imports"""

import os
import time

import numpy as np
import pandas as pd
import requests

"""## 1. Config"""

# Every input and output lives in DATA_DIR. In Colab that is a Google Drive folder, so
# files survive a runtime reset; run locally, it is the project folder.
IN_COLAB = False
try:
    import google.colab                   # importable in a Colab SUBPROCESS too
    IN_COLAB = True
except ImportError:                       # not in Colab: repo root is this script's parent
    ROOT = os.environ.get("CAPSTONE_ROOT") or (
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if "__file__" in globals() else os.getcwd())
if IN_COLAB:
    # `!python script.py` runs in a subprocess, which has no IPython kernel - and
    # drive.mount() needs one to ask the frontend for access, so there it dies with
    # "AttributeError: 'NoneType' object has no attribute 'kernel'". Mount once from the
    # notebook; a subprocess then simply uses the mount that is already there.
    if not os.environ.get("CAPSTONE_ROOT") \
            and not os.path.isdir("/content/drive/MyDrive"):
        from google.colab import drive    # only reachable with a kernel, i.e. in a cell
        drive.mount("/content/drive")
    # CAPSTONE_ROOT wins: drive.mount() is unreliable on Colab (colabtools #5944,
    # #6137), and the Drive API can fetch the data to local disk instead.
    ROOT = os.environ.get("CAPSTONE_ROOT") or "/content/drive/MyDrive/capstone"
# Folder layout (see README.md): data/ holds pipeline inputs and outputs, ground_truth/ the
# hand-checked values and verification report, reports/ run logs and evaluation output.
DATA_DIR    = os.path.join(ROOT, "data")
GT_DIR      = os.path.join(ROOT, "ground_truth")
REPORTS_DIR = os.path.join(ROOT, "reports")
for d in (DATA_DIR, GT_DIR, REPORTS_DIR):
    os.makedirs(d, exist_ok=True)
print(f"ROOT = {ROOT}")

# SEC blocks requests without a User-Agent identifying you + a contact email.
# A 403 / "Request Rate Threshold Exceeded" page is usually THIS, not a real rate limit.
HEADERS = {"User-Agent": "Student mokshgoelwork@gmail.com"}

TICKERS_URL      = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_BASE = "https://data.sec.gov/submissions/"
ARCHIVES_BASE    = "https://www.sec.gov/Archives/edgar/data"

# PINNED window, in calendar years (see D-13). A rolling today()-based cutoff makes the
# corpus non-reproducible: it silently changed 96 -> 95 rows in six days when Micron's
# FY2016 aged out. Widening the study means editing these two numbers deliberately.
START_YEAR     = 2016
END_YEAR       = 2025
TARGET_FORM    = "10-K"     # strict: excludes 10-K/A amendments (see NOTES.md D-5)
REQUEST_PAUSE  = 0.2        # SEC fair-access limit is ~10 req/sec

OUTPUT_CSV     = os.path.join(DATA_DIR, "filings_10k_10yr.csv")

MY_TICKERS = [
    # Semiconductors - physical chips: inventory, cost of goods, cyclical gross margins
    "NVDA",   # Nvidia - AI hardware bellwether; AI shows up directly in the numbers
    "AMD",    # Advanced Micro Devices - Nvidia's main GPU competitor
    "AVGO",   # Broadcom - AI networking + custom silicon
    "MU",     # Micron - memory; the most cyclical, best contrast case

    # Software / platforms - near-zero marginal cost, very high gross margins
    "MSFT",   # Microsoft - Azure + OpenAI exposure, buried in a diversified giant
    "GOOGL",  # Alphabet - Gemini/DeepMind, inside search advertising
    "META",   # Meta - heavy AI infra spend, ad-driven revenue
    "PLTR",   # Palantir - closest to a pure-play AI software name

    # Cloud infrastructure - the "picks and shovels" of AI compute
    "AMZN",   # Amazon - AWS is the AI-relevant part; retail dominates the statements
    "ORCL",   # Oracle - aggressive AI-cloud pivot; interesting late mover
]

# Companies that changed legal entity and therefore CIK. EDGAR does NOT backfill
# the old filings onto the new CIK, so the predecessor must be fetched separately.
# See NOTES.md I-3.
PREDECESSOR_CIKS = {
    "AVGO": ["0001649338"],   # Broadcom Pte. Ltd - pre-2018 Singapore -> Delaware move
}

# OPTIONAL cross-check only - nothing is derived from this table any more (D-16).
# calendar_year is computed from the period dates; where a ticker has an entry here,
# the computed offset (calendar_year - fiscal_year) must match it or the run stops.
# A new ticker needs no entry: it is simply reported as "derived, unchecked".
EXPECTED_OFFSETS = {
    "NVDA": -1,   # last Sunday of January
    "MSFT": -1,   # June 30 (184 days fall in the start year - D-16)
    "ORCL": -1,   # May 31
    "MU":    0,   # Thursday nearest Aug 31
    "AVGO":  0,   # Sunday nearest Oct 31
    "AMD":   0,   # last Saturday of December
    "AMZN":  0, "GOOGL": 0, "META": 0, "PLTR": 0,   # December 31
}

# Archive-pruning floor only - the real filter is on calendar_year further down.
# Deliberately one year loose: a period mapping to calendar START_YEAR can end as late
# as mid-(START_YEAR+1), so this must sit below the earliest report_date we could need.
CUTOFF = pd.Timestamp(f"{START_YEAR - 1}-01-01")
print(f"Target window: calendar {START_YEAR}-{END_YEAR} | archive floor {CUTOFF.date()}")

"""## 2. Helper functions"""

def get_edgar_data(url, max_retries=3):
    """GET + parse JSON from EDGAR, with a polite pause and exponential backoff.

    Returns None rather than raising, so one bad company cannot kill the loop.
    """
    for attempt in range(max_retries):
        try:
            response = requests.get(url, headers=HEADERS, timeout=30)
            response.raise_for_status()      # note the (): without it, nothing is checked
            time.sleep(REQUEST_PAUSE)
            return response.json()
        except requests.exceptions.RequestException as e:
            wait = 2 ** attempt
            print(f"    [retry {attempt + 1}/{max_retries}] {e} - waiting {wait}s")
            time.sleep(wait)
    print(f"    [FAILED] {url}")
    return None


def get_cik_list(tickers):
    """Map tickers -> CIK.

    company_tickers.json is a dict-of-dicts keyed by ROW NUMBER, not a list,
    so orient="index" is what turns cik_str/ticker/title into columns.
    """
    data = get_edgar_data(TICKERS_URL)
    df = pd.DataFrame.from_dict(data, orient="index")

    df = df[df["ticker"].isin(tickers)].copy()
    df = df.rename(columns={"cik_str": "cik", "title": "company"})
    df["cik_padded"] = df["cik"].astype(str).str.zfill(10)   # data.sec.gov needs 10 digits

    missing = set(tickers) - set(df["ticker"])
    if missing:
        print(f"WARNING - tickers not found in EDGAR: {sorted(missing)}")

    return df[["ticker", "company", "cik", "cik_padded"]].reset_index(drop=True)


def get_company_filings(cik_padded, cutoff):
    """Full filing history for one company: filings.recent + the older archives.

    filings.recent is capped at ~1000 filings of ANY form. Chatty filers burn
    through it on Form 4 / 144 insider paperwork, so their older 10-Ks spill into
    filings.files - pointers to separate JSON pages that must be fetched.
    Archives whose filingTo predates the cutoff are skipped: a filing can never
    report a period ending after it was filed, so that prune is safe.
    """
    data = get_edgar_data(f"{SUBMISSIONS_BASE}CIK{cik_padded}.json")
    if data is None:
        return None

    frames = [pd.DataFrame(data["filings"]["recent"])]

    for f in data["filings"].get("files", []):
        if pd.to_datetime(f["filingTo"]) < cutoff:
            continue
        page = get_edgar_data(SUBMISSIONS_BASE + f["name"])
        if page is not None:
            frames.append(pd.DataFrame(page))

    frames = [f for f in frames if not f.empty]   # avoids the all-NA concat FutureWarning
    return pd.concat(frames, ignore_index=True) if frames else None


def build_doc_url(cik, accession_number, primary_document):
    """Direct URL to the 10-K HTML. Archives paths use the UNPADDED cik and the
    accession number with its dashes stripped."""
    acc = accession_number.replace("-", "")
    return f"{ARCHIVES_BASE}/{int(cik)}/{acc}/{primary_document}"


def majority_calendar_year(start, end):
    """The calendar year holding the majority of a period's days (both ends inclusive).

    This replaces the hardcoded offset table (D-16). It needs nothing but the period
    dates, so a new company - whatever its fiscal calendar - is binned correctly with
    no configuration. An exact tie (a 364-day year split 182/182) goes to the START
    year, the same side MSFT's 184/181 split lands on.
    """
    start, end = pd.to_datetime(start), pd.to_datetime(end)
    jan1 = pd.to_datetime(end.dt.year.astype(str) + "-01-01")
    days_in_end_year = (end - start.where(start > jan1, jan1)).dt.days + 1
    total_days = (end - start).dt.days + 1
    return pd.Series(np.where(2 * days_in_end_year > total_days,
                              end.dt.year, end.dt.year - 1), index=end.index)


def fiscal_year_label(report_date):
    """The company's OWN fiscal-year label, as printed in the filing ("fiscal 2025").

    Normally the year the period ends in (NVDA's year ending 26-Jan-2025 is "fiscal
    2025"). The exception is the 52/53-week convention: a year ending in the first
    week of January is named for the year that just finished. None of the current ten
    hit this; it exists so a new company does not. Path B verifies this label against
    the `fy` XBRL reports for the filing's own period.
    """
    d = pd.to_datetime(report_date)
    first_week_jan = (d.dt.month == 1) & (d.dt.day <= 7)
    return pd.Series(np.where(first_week_jan, d.dt.year - 1, d.dt.year), index=d.index)

"""## 3. Main loop - fetch every company's filing history"""

companies = get_cik_list(MY_TICKERS)
print(companies.to_string(index=False))

# One fetch target per CIK, not per company: a ticker with a predecessor entity
# needs both. ticker stays the stable business key; cik is whichever entity
# actually filed (that is the CIK the doc URL and companyfacts lookup must use).
targets = []
for row in companies.itertuples(index=False):
    targets.append(dict(ticker=row.ticker, company=row.company,
                        cik=row.cik, cik_padded=row.cik_padded, predecessor=False))
    for pc in PREDECESSOR_CIKS.get(row.ticker, []):
        targets.append(dict(ticker=row.ticker, company=row.company,
                            cik=int(pc), cik_padded=pc, predecessor=True))

all_filings = []

for t in targets:
    tag = " [predecessor]" if t["predecessor"] else ""
    print(f"\n{t['ticker']} ({t['company']}) CIK{t['cik_padded']}{tag}")

    df = get_company_filings(t["cik_padded"], CUTOFF)
    if df is None:
        print("  skipped - no data")
        continue

    df["ticker"]          = t["ticker"]
    df["company"]         = t["company"]
    df["cik"]             = t["cik"]
    df["cik_padded"]      = t["cik_padded"]
    df["predecessor_cik"] = t["predecessor"]

    n_10k = (df["form"] == TARGET_FORM).sum()
    print(f"  {len(df):,} total filings | {n_10k} {TARGET_FORM}s (all years)")

    all_filings.append(df)

raw = pd.concat(all_filings, ignore_index=True)
print(f"\nRaw filings across all companies: {len(raw):,}")

"""## 4. Filter to 10-Ks inside the window

Both the fiscal-year label and the calendar year are derived from the period dates -
no per-company table (D-16). The index only has the period END (`reportDate`), so
the period is taken as the 12 months ending there. Path B re-derives calendar_year
from each filing's true XBRL start/end and checks the two agree.
"""

def enrich(df):
    """Dates, fiscal/calendar year, doc URL, window filter, dedupe."""
    df = df.copy()
    # reportDate = fiscal period END. filingDate = when it was submitted, 1-3 months later.
    df["report_date"] = pd.to_datetime(df["reportDate"], errors="coerce")
    df["filing_date"] = pd.to_datetime(df["filingDate"])

    no_period = df["report_date"].isna()
    if no_period.any():
        print(f"  dropped {no_period.sum()} {df['form'].iloc[0]} rows with no reportDate:")
        print(df.loc[no_period, ["ticker", "accessionNumber", "filingDate"]].to_string(index=False))
        df = df[~no_period].copy()

    # fiscal_year = the company's OWN label. The vector store and every quoted passage
    # must use this, or citations contradict the document they cite.
    df["fiscal_year"] = fiscal_year_label(df["report_date"])

    # calendar_year = the year holding most of the period's days. SQL aggregates on
    # this, so "2024" means the same economic period across all companies.
    est_start = df["report_date"] - pd.DateOffset(years=1) + pd.Timedelta(days=1)
    df["calendar_year"] = majority_calendar_year(est_start, df["report_date"])

    # The real window filter: calendar years, so every company covers the same
    # economic span. For NVDA / MSFT / ORCL this pulls in fiscal years 2017-2026.
    df = df[df["calendar_year"].between(START_YEAR, END_YEAR)].copy()

    df["doc_url"] = df.apply(
        lambda r: build_doc_url(r["cik"], r["accessionNumber"], r["primaryDocument"]), axis=1
    )

    # recent and the archives can overlap at the boundary -> dedupe on the true PK
    before = len(df)
    df = df.drop_duplicates(subset="accessionNumber")
    if before != len(df):
        print(f"  dropped {before - len(df)} duplicate accession numbers")

    return df.rename(columns={"accessionNumber": "accession_number",
                              "primaryDocument": "primary_document"})


COLUMNS = ["ticker", "company", "cik", "cik_padded", "predecessor_cik",
           "form", "fiscal_year", "calendar_year", "report_date", "filing_date",
           "accession_number", "primary_document", "doc_url"]

filings = enrich(raw[raw["form"] == TARGET_FORM])[COLUMNS]
filings = filings.sort_values(["ticker", "calendar_year"]).reset_index(drop=True)
print(f"10-Ks in window: {len(filings)}")

# Cross-check the derived offset against the optional expectation table. If a company
# changes its fiscal calendar this fails loudly instead of silently shifting aggregates.
offset = filings["calendar_year"] - filings["fiscal_year"]
checked = filings["ticker"].isin(EXPECTED_OFFSETS)
bad = filings[checked & (offset != filings["ticker"].map(EXPECTED_OFFSETS))]
if len(bad):
    print("Derived calendar_year disagrees with EXPECTED_OFFSETS:")
    print(bad[["ticker", "fiscal_year", "report_date", "calendar_year"]].to_string(index=False))
    raise AssertionError("fiscal calendar changed, or the majority-of-days rule is wrong")
unchecked = sorted(set(filings["ticker"]) - set(EXPECTED_OFFSETS))
print(f"Derived calendar_year matches EXPECTED_OFFSETS on {checked.sum()} rows"
      + (f" | derived, unchecked: {unchecked}" if unchecked else ""))

"""## 5. Sanity checks

Output size is the cheapest bug detector available - two real bugs were caught
this way already. Expect ~10 rows per company, one per fiscal year, no gaps.
"""

print("Coverage and fiscal-year -> calendar-year mapping:")
summary = filings.groupby("ticker").apply(
    lambda g: pd.Series({
        "n":         len(g),
        "fy_ends":   ", ".join(sorted(g["report_date"].dt.strftime("%m-%d").unique())),
        "offset":    sorted((g["calendar_year"] - g["fiscal_year"]).unique().tolist()),
        "fiscal":    f"{g['fiscal_year'].min()}-{g['fiscal_year'].max()}",
        "calendar":  f"{g['calendar_year'].min()}-{g['calendar_year'].max()}",
    }),
    include_groups=False,
)
print(summary.to_string())

print("\nDuplicate (ticker, calendar_year) pairs - should be empty:")
dupes = filings[filings.duplicated(subset=["ticker", "calendar_year"], keep=False)]
print(dupes[["ticker", "calendar_year", "accession_number"]].to_string(index=False)
      if len(dupes) else "  none")

print("\nGaps in calendar-year coverage:")
found_gap = False
for tk, g in filings.groupby("ticker"):
    years = set(g["calendar_year"])
    gaps = sorted(set(range(min(years), max(years) + 1)) - years)
    if gaps:
        print(f"  {tk}: missing {gaps}")
        found_gap = True
if not found_gap:
    print("  none")

print("\nNulls per column:")
print(filings.isna().sum().to_string())

"""## 6. Write the index"""

filings.to_csv(OUTPUT_CSV, index=False)
print(f"\nWrote {len(filings)} rows -> {OUTPUT_CSV}")
filings.head(12)

"""## 7. Reading it back

The CSV stores cik_padded correctly as "0000002488", but pandas' reader coerces
it to int64 on load and eats the leading zeros - which would silently produce
`CIK2488.json` (404) downstream. Always re-read with an explicit dtype:
"""

filings = pd.read_csv(
    OUTPUT_CSV,
    dtype={"cik_padded": str, "accession_number": str},
    parse_dates=["report_date", "filing_date"],
)
assert filings["cik_padded"].str.len().eq(10).all(), "cik_padded lost its zero padding"
print(f"Re-read OK: {filings.shape[0]} rows, cik_padded intact "
      f"(e.g. {filings['cik_padded'].iloc[0]})")
