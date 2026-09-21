# -*- coding: utf-8 -*-
"""Ingestion_Pipeline.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 1: build a clean 10-K filings INDEX (not content).

This index is the spine both downstream paths hang off:
  Path A (qualitative) -> doc_url -> 10-K HTML -> chunks -> vector DB
  Path B (quantitative) -> cik    -> companyfacts XBRL   -> SQL

Colab: runs top-to-bottom, no local files required.
"""

"""## 0. Imports"""

import requests
import pandas as pd
import time

"""## 1. Config"""

# SEC blocks requests without a User-Agent identifying you + a contact email.
# A 403 / "Request Rate Threshold Exceeded" page is usually THIS, not a real rate limit.
HEADERS = {"User-Agent": "Student mokshgoelwork@gmail.com"}

TICKERS_URL      = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_BASE = "https://data.sec.gov/submissions/"
ARCHIVES_BASE    = "https://www.sec.gov/Archives/edgar/data"

# PINNED window, in calendar years (see D-13). A rolling today()-based cutoff makes the
# corpus non-reproducible: it silently changed 96 -> 95 rows in six days when Micron's
# FY2016 aged out. Widening the study means editing these two numbers deliberately.
START_YEAR    = 2016
END_YEAR      = 2025
TARGET_FORM   = "10-K"      # strict: excludes 10-K/A amendments (see NOTES.md D-5)
REQUEST_PAUSE = 0.2         # SEC fair-access limit is ~10 req/sec
OUTPUT_CSV    = "filings_10k_10yr.csv"

# Hardcoded fiscal calendars. `offset` maps a company's OWN fiscal-year label to the
# calendar year that period mostly covers: calendar_year = fiscal_year + offset.
# Note the fy_end descriptions are anchors, not fixed dates - AMD, AVGO, MU and NVDA
# are 52/53-week filers whose period end drifts by up to a week (AVGO 10-29..11-04,
# MU 08-28..09-03), so the END MONTH IS NOT A STABLE FACT for two of them. The offset
# is stable; that is why it, and not the month, is what gets hardcoded. See NOTES.md D-12.
FISCAL_CALENDAR = {
    "NVDA":  {"fy_end": "last Sunday of January",    "offset": -1},
    "MSFT":  {"fy_end": "June 30",                   "offset": -1},
    "ORCL":  {"fy_end": "May 31",                    "offset": -1},
    "MU":    {"fy_end": "Thursday nearest Aug 31",   "offset":  0},
    "AVGO":  {"fy_end": "Sunday nearest Oct 31",     "offset":  0},
    "AMD":   {"fy_end": "last Saturday of December", "offset":  0},
    "AMZN":  {"fy_end": "December 31",               "offset":  0},
    "GOOGL": {"fy_end": "December 31",               "offset":  0},
    "META":  {"fy_end": "December 31",               "offset":  0},
    "PLTR":  {"fy_end": "December 31",               "offset":  0},
}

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

assert set(MY_TICKERS) == set(FISCAL_CALENDAR), (
    f"FISCAL_CALENDAR out of sync with MY_TICKERS: {set(MY_TICKERS) ^ set(FISCAL_CALENDAR)}"
)

# Archive-pruning floor only - the real filter is on calendar_year further down.
# Deliberately one year loose: a period mapping to calendar START_YEAR can end as late
# as mid-(START_YEAR+1) for the offset -1 companies, and as early as Aug of START_YEAR
# for Micron, so this must sit below the earliest report_date we could need.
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

"""## 4. Filter to 10-Ks inside the window"""

filings = raw[raw["form"] == TARGET_FORM].copy()

# reportDate = fiscal period END. filingDate = when it was submitted, 2-3 months later.
filings["report_date"] = pd.to_datetime(filings["reportDate"])
filings["filing_date"] = pd.to_datetime(filings["filingDate"])

# fiscal_year = the company's OWN label, the one printed in the filing ("fiscal 2025").
# The vector store and every quoted passage must use this, or citations contradict the
# document they cite.
filings["fiscal_year"] = filings["report_date"].dt.year

# calendar_year = the year that fiscal period mostly covers. SQL aggregates on this,
# so "2024" means the same economic period across all ten companies.
filings["calendar_year"] = filings["fiscal_year"] + filings["ticker"].map(
    lambda t: FISCAL_CALENDAR[t]["offset"]
)

# Validate the hardcoded offsets instead of trusting them. The midpoint of a 12-month
# period reproduces the offset independently: a fiscal year ending on report_date began
# ~12 months earlier, so its midpoint is report_date - 6 months. If a company ever
# changes its fiscal calendar, this fails loudly rather than silently corrupting every
# aggregate downstream.
derived = (filings["report_date"] - pd.DateOffset(months=6)).dt.year
mismatch = filings[derived != filings["calendar_year"]]
if len(mismatch):
    print("FISCAL_CALENDAR offset disagrees with the midpoint rule:")
    print(mismatch[["ticker", "fiscal_year", "report_date", "calendar_year"]].to_string(index=False))
    raise AssertionError("hardcoded offset does not match the data - check FISCAL_CALENDAR")
print(f"FISCAL_CALENDAR validated against midpoint rule on all {len(filings)} rows")

# The real window filter: calendar years, so every company covers the same economic
# span. For the offset -1 companies this pulls in fiscal years 2017-2026.
filings = filings[filings["calendar_year"].between(START_YEAR, END_YEAR)]

filings["doc_url"] = filings.apply(
    lambda r: build_doc_url(r["cik"], r["accessionNumber"], r["primaryDocument"]), axis=1
)

# recent and the archives can overlap at the boundary -> dedupe on the true PK
before = len(filings)
filings = filings.drop_duplicates(subset="accessionNumber")
if before != len(filings):
    print(f"Dropped {before - len(filings)} duplicate accession numbers")

filings = filings[[
    "ticker", "company", "cik", "cik_padded", "predecessor_cik",
    "form", "fiscal_year", "calendar_year", "report_date", "filing_date",
    "accessionNumber", "primaryDocument", "doc_url",
]].rename(columns={
    "accessionNumber": "accession_number",
    "primaryDocument": "primary_document",
})

filings = filings.sort_values(["ticker", "calendar_year"]).reset_index(drop=True)
print(f"10-Ks in window: {len(filings)}")

"""## 5. Sanity checks

Output size is the cheapest bug detector available - two real bugs were caught
this way already. Expect ~10 rows per company, one per fiscal year, no gaps.
"""

print("Coverage and fiscal-year -> calendar-year mapping:")
summary = filings.groupby("ticker").apply(
    lambda g: pd.Series({
        "n":         len(g),
        "fy_end":    FISCAL_CALENDAR[g.name]["fy_end"],
        "offset":    FISCAL_CALENDAR[g.name]["offset"],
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
