# -*- coding: utf-8 -*-
"""Load_SQL.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 6: load the pipeline's CSVs into SQLite - the quantitative path's query layer.

Reads  : filings_10k_10yr.csv   (ingestion_pipeline.py)
         financials_long.csv    (path_b_financials.py)
         ground_truth_manual.csv
Writes : capstone.db            (SQLite, one file)

The database is a BUILD OUTPUT: dropped and rebuilt from the CSVs on every run, never
edited by hand. The CSVs stay the reviewable, diffable source of truth; this script can
be re-run in seconds without touching SEC.

No server or account needed - sqlite3 ships with Python. In Colab, point DATA_DIR at a
Google Drive folder so capstone.db survives a runtime reset.
"""

"""## 0. Imports"""

import os
import shutil
import sqlite3

import pandas as pd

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

INDEX_CSV     = os.path.join(DATA_DIR, "filings_10k_10yr.csv")
FACTS_CSV     = os.path.join(DATA_DIR, "financials_long.csv")
MANUAL_GT_CSV = os.path.join(GT_DIR, "ground_truth_manual.csv")
DB_PATH       = os.path.join(DATA_DIR, "capstone.db")

# Drive is a network mount with no real file locking, and SQLite needs it. Building
# straight onto Drive produces a file that exists but is EMPTY when downloaded - the
# writes never flush. So build on Colab's local disk, then copy the finished file over.
DB_BUILD = "/content/capstone.db" if IN_COLAB else DB_PATH

# Peer groups - the study design, not something the data can tell us.
#
# A company belongs to EVERY group that describes it, not one (D-57). These are
# conglomerates: Microsoft sells Azure and Office, Amazon sells AWS and parcels,
# Oracle sells databases and cloud. Forcing one label per company made "the cloud
# average" mean AMZN + ORCL - no Azure, no GCP - while looking authoritative.
# First group listed is the primary, kept in companies.peer_group for the one-label
# callers; the full membership lives in company_peer_groups, one row per pair.
GROUPS = {
    "NVDA":  ["semiconductors"],
    "AMD":   ["semiconductors"],
    "AVGO":  ["semiconductors"],
    "MU":    ["semiconductors"],
    "MSFT":  ["software_platforms", "cloud_infrastructure"],
    "GOOGL": ["software_platforms", "cloud_infrastructure"],
    "AMZN":  ["software_platforms", "cloud_infrastructure"],
    "ORCL":  ["cloud_infrastructure", "software_platforms"],
    "META":  ["software_platforms"],
    "PLTR":  ["software_platforms"],
}

# The router's FIXED vocabulary (D-10): it may only ask for a metric listed here.
# source = 'fact' -> a row in financial_facts; 'view' -> computed in v_ratios.
METRICS = [
    # metric,              statement,       source, description
    ("revenue",             "income",        "fact", "Total revenue (net sales)"),
    ("cost_of_revenue",     "income",        "fact", "Cost of revenue / cost of goods sold"),
    ("gross_profit",        "income",        "fact", "Revenue minus cost of revenue"),
    ("rnd_expense",         "income",        "fact", "Research and development expense"),
    ("sga",                 "income",        "fact", "Selling, general and administrative expense"),
    ("operating_income",    "income",        "fact", "Operating income (loss)"),
    ("net_income",          "income",        "fact", "Net income (loss) attributable to the company"),
    ("eps_diluted",         "income",        "fact", "Diluted earnings per share, latest split basis"),
    ("diluted_shares",      "income",        "fact", "Weighted-average diluted shares, latest split basis"),
    ("cash_from_ops",       "cash_flow",     "fact", "Net cash provided by operating activities"),
    ("capex",               "cash_flow",     "fact", "Purchases of property and equipment (capital expenditure)"),
    ("sbc",                 "cash_flow",     "fact", "Stock-based compensation expense"),
    ("assets",              "balance_sheet", "fact", "Total assets at fiscal year end"),
    ("cash",                "balance_sheet", "fact", "Cash and cash equivalents at fiscal year end"),
    ("inventory",           "balance_sheet", "fact", "Inventory, net, at fiscal year end"),
    ("long_term_debt",      "balance_sheet", "fact", "Long-term debt, non-current portion"),
    ("stockholders_equity", "balance_sheet", "fact", "Total stockholders' equity at fiscal year end"),
    ("liabilities",         "balance_sheet", "fact", "Total liabilities at fiscal year end"),
    ("gross_margin",        "ratio",         "view", "gross_profit / revenue"),
    ("operating_margin",    "ratio",         "view", "operating_income / revenue"),
    ("net_margin",          "ratio",         "view", "net_income / revenue"),
    ("rnd_intensity",       "ratio",         "view", "rnd_expense / revenue"),
    ("free_cash_flow",      "cash_flow",     "view", "cash_from_ops - capex"),
    ("fcf_margin",          "ratio",         "view", "(cash_from_ops - capex) / revenue"),
]
FACT_METRICS = [m for m, _, src, _ in METRICS if src == "fact"]

"""## 2. Schema

Four tables, keyed so that every number traces to one filing (D-3, D-14):

  companies        one row per company
  filings          one row per 10-K - the same documents Path A chunks
  metrics          the router's vocabulary
  financial_facts  one row per company x filing x metric

`calendar_year` is the comparison axis for SQL; `fiscal_year` is the company's own
label, kept for citations (D-12, D-16).
"""

SCHEMA = """
CREATE TABLE companies (
    ticker          TEXT PRIMARY KEY,
    company         TEXT NOT NULL,
    peer_group      TEXT NOT NULL,
    cik             INTEGER NOT NULL,          -- current filing entity
    fy_end          TEXT NOT NULL,             -- MM-DD of the latest fiscal year end
    first_calendar_year INTEGER NOT NULL,
    last_calendar_year  INTEGER NOT NULL
);

CREATE TABLE company_peer_groups (
    ticker        TEXT NOT NULL REFERENCES companies(ticker),
    peer_group    TEXT NOT NULL,
    primary_group INTEGER NOT NULL,            -- 0/1: the label in companies.peer_group
    PRIMARY KEY (ticker, peer_group)
);

CREATE INDEX ix_peer_group ON company_peer_groups (peer_group);

CREATE TABLE filings (
    accession_number TEXT PRIMARY KEY,
    ticker           TEXT NOT NULL REFERENCES companies(ticker),
    cik              INTEGER NOT NULL,         -- entity that actually filed (D-6)
    predecessor_cik  INTEGER NOT NULL,         -- 1 = AVGO pre-2018 entity
    form             TEXT NOT NULL,
    fiscal_year      INTEGER NOT NULL,
    calendar_year    INTEGER NOT NULL,
    report_date      TEXT NOT NULL,            -- fiscal period end, ISO date
    filing_date      TEXT NOT NULL,
    primary_document TEXT NOT NULL,
    doc_url          TEXT NOT NULL,
    UNIQUE (ticker, calendar_year)
);

CREATE TABLE metrics (
    metric      TEXT PRIMARY KEY,
    statement   TEXT NOT NULL,                 -- income / cash_flow / balance_sheet / ratio
    source      TEXT NOT NULL CHECK (source IN ('fact', 'view')),
    unit        TEXT,                          -- USD / USD/shares / shares / ratio
    description TEXT NOT NULL
);

CREATE TABLE financial_facts (
    ticker              TEXT NOT NULL REFERENCES companies(ticker),
    metric              TEXT NOT NULL REFERENCES metrics(metric),
    calendar_year       INTEGER NOT NULL,
    fiscal_year         INTEGER NOT NULL,
    unit                TEXT NOT NULL,
    value               REAL,                  -- headline: latest, split-adjusted (D-17, D-18)
    value_as_reported   REAL,                  -- as printed in this filing; NULL if absent
    restated            INTEGER NOT NULL,      -- 0/1: the two values differ beyond rounding
    derived             INTEGER NOT NULL,      -- 0/1: computed by formula, not tagged
    split_factor        REAL NOT NULL,
    period_start        TEXT,
    period_end          TEXT NOT NULL,
    accession_number    TEXT NOT NULL REFERENCES filings(accession_number),
    concept_as_reported TEXT,
    concept_used        TEXT NOT NULL,
    source_accn         TEXT,                  -- newest filing carrying the headline value
    source_filed        TEXT,
    restated_in         TEXT,                  -- FIRST filing to carry it: where it entered (D-48)
    restated_in_filed   TEXT,
    component_accns     TEXT,                  -- derived rows: operand=accn@filed, each one (O-23)
    tag_conflict        INTEGER NOT NULL,
    alt_values          TEXT,
    sec_frame           TEXT,
    note                TEXT,
    PRIMARY KEY (ticker, metric, accession_number),
    UNIQUE (ticker, metric, calendar_year)
);

CREATE INDEX ix_facts_lookup ON financial_facts (ticker, calendar_year, metric);
CREATE INDEX ix_facts_metric ON financial_facts (metric, calendar_year);
"""

"""## 3. Views - the arithmetic lives here, never in the LLM

The router asks for "operating_margin"; SQL computes it. All views use the headline
`value` (latest basis, split-adjusted), so a series is comparable across years as far as
the filings allow (see NOTES.md O-10 for the limits).

Growth is NOT a view. It is a computation the router names - change, percent_change,
average, trend - applied in `quant()` over whatever rows the query returned, which works
for any span and for ratio metrics too. A `v_growth` view existed and was deleted (D-53):
year-on-year only, so it could not answer "2020 to 2025", and nothing read it.
"""

wide_cols = ",\n    ".join(
    f"MAX(CASE WHEN f.metric = '{m}' THEN f.value END) AS {m}" for m in FACT_METRICS)

VIEWS = f"""
-- One row per company-year, one column per metric.
CREATE VIEW v_financials_wide AS
SELECT
    f.ticker, f.calendar_year, f.fiscal_year, f.accession_number,
    {wide_cols}
FROM financial_facts f
GROUP BY f.ticker, f.calendar_year, f.fiscal_year, f.accession_number;

-- Ratios and free cash flow. NULL where an input is missing - never a guessed 0.
CREATE VIEW v_ratios AS
SELECT
    ticker, calendar_year, fiscal_year, accession_number,
    gross_profit     * 1.0 / NULLIF(revenue, 0)     AS gross_margin,
    operating_income * 1.0 / NULLIF(revenue, 0)     AS operating_margin,
    net_income       * 1.0 / NULLIF(revenue, 0)     AS net_margin,
    rnd_expense      * 1.0 / NULLIF(revenue, 0)     AS rnd_intensity,
    cash_from_ops - capex                           AS free_cash_flow,
    (cash_from_ops - capex) * 1.0 / NULLIF(revenue, 0) AS fcf_margin
FROM v_financials_wide;

-- Year-on-year change for every stored metric. Joins on calendar_year - 1 explicitly,
-- so a missing year yields no row instead of silently comparing across a gap.
-- same_concept = 0 flags a tag change between the two years: check for a basis break.
"""

"""## 4. Load"""

index = pd.read_csv(INDEX_CSV, dtype={"cik_padded": str, "accession_number": str})
facts = pd.read_csv(FACTS_CSV, dtype={"cik_padded": str, "accession_number": str,
                                      "source_accn": str})
print(f"CSVs: {len(index)} filings, {len(facts):,} facts")

# Units per metric, taken from the data; views are ratios except free cash flow.
units = facts.groupby("metric")["unit"].first().to_dict()
units.update({m: "ratio" for m, _, src, _ in METRICS if src == "view"})
units["free_cash_flow"] = "USD"

current = index[~index["predecessor_cik"]]
companies = (index.sort_values("report_date").groupby("ticker")
             .agg(company=("company", "first"),
                  first_calendar_year=("calendar_year", "min"),
                  last_calendar_year=("calendar_year", "max"),
                  fy_end=("report_date", lambda s: s.iloc[-1][5:]))
             .join(current.groupby("ticker")["cik"].first())
             .reset_index())
missing = sorted(set(companies["ticker"]) - set(GROUPS))
assert not missing, f"add these tickers to GROUPS: {missing}"
companies["peer_group"] = companies["ticker"].map(lambda t: GROUPS[t][0])

# One row per membership, so "who is in cloud_infrastructure?" is a WHERE and not
# a string parse. primary_group marks the row that companies.peer_group repeats.
peer_groups = pd.DataFrame(
    [(t, g, int(i == 0)) for t in companies["ticker"] for i, g in enumerate(GROUPS[t])],
    columns=["ticker", "peer_group", "primary_group"])

metrics = pd.DataFrame(METRICS, columns=["metric", "statement", "source", "description"])
metrics["unit"] = metrics["metric"].map(units)
unknown = set(facts["metric"]) - set(metrics["metric"])
assert not unknown, f"metrics in the facts file but not in the vocabulary: {unknown}"

filings = index[["accession_number", "ticker", "cik", "predecessor_cik", "form",
                 "fiscal_year", "calendar_year", "report_date", "filing_date",
                 "primary_document", "doc_url"]].copy()
filings["predecessor_cik"] = filings["predecessor_cik"].astype(int)

fact_cols = ["ticker", "metric", "calendar_year", "fiscal_year", "unit", "value",
             "value_as_reported", "restated", "derived", "split_factor", "period_start",
             "period_end", "accession_number", "concept_as_reported", "concept_used",
             "source_accn", "source_filed", "restated_in", "restated_in_filed",
             "component_accns", "tag_conflict", "alt_values", "sec_frame", "note"]
facts_out = facts[fact_cols].copy()
for c in ["restated", "derived", "tag_conflict"]:
    facts_out[c] = facts_out[c].astype(int)
for c in ["period_start", "period_end", "source_filed", "restated_in_filed"]:  # ISO, no time
    facts_out[c] = pd.to_datetime(facts_out[c]).dt.strftime("%Y-%m-%d")

# Rebuild from scratch every run - the DB is an output, not a store of record.
for p in {DB_BUILD, DB_PATH}:
    if os.path.exists(p):
        os.remove(p)
conn = sqlite3.connect(DB_BUILD)
conn.execute("PRAGMA foreign_keys = ON")
conn.executescript(SCHEMA)

# Parents before children, so foreign keys are enforced on insert.
for name, df in [("companies", companies), ("company_peer_groups", peer_groups),
                 ("metrics", metrics),
                 ("filings", filings), ("financial_facts", facts_out)]:
    df.to_sql(name, conn, if_exists="append", index=False)
conn.executescript(VIEWS)
conn.commit()
print(f"Built {DB_BUILD} ({os.path.getsize(DB_BUILD) / 1e6:.2f} MB)")

"""## 5. Validation"""

q = lambda sql, params=(): pd.read_sql_query(sql, conn, params=params)

counts = {t: int(q(f"SELECT COUNT(*) n FROM {t}")["n"][0])
          for t in ["companies", "company_peer_groups", "filings", "metrics",
                    "financial_facts"]}
print(f"Row counts: {counts}")
assert counts["filings"] == len(index), "filings row count differs from the CSV"
assert counts["financial_facts"] == len(facts), "facts row count differs from the CSV"

one_primary = q("""SELECT ticker, SUM(primary_group) n FROM company_peer_groups
                   GROUP BY 1 HAVING n != 1""")
assert one_primary.empty, f"companies without exactly one primary group:\n{one_primary}"
print("Peer groups: " + "; ".join(
    f"{r.peer_group} = {r.tickers}" for r in q(
        """SELECT peer_group, GROUP_CONCAT(ticker, ', ') tickers
           FROM (SELECT * FROM company_peer_groups ORDER BY ticker)
           GROUP BY peer_group ORDER BY peer_group""").itertuples()))

fk = q("PRAGMA foreign_key_check")
assert fk.empty, f"foreign key violations:\n{fk}"
print("Foreign keys: every fact points at a real filing, company and metric")

dupes = q("""SELECT ticker, metric, calendar_year, COUNT(*) n FROM financial_facts
             GROUP BY 1, 2, 3 HAVING n > 1""")
assert dupes.empty, f"duplicate company-metric-years:\n{dupes}"
print("Duplicates: none")

# Hand-checked values (ground truth level 3) must survive the load unchanged.
if os.path.exists(MANUAL_GT_CSV):
    man = pd.read_csv(MANUAL_GT_CSV).dropna(subset=["printed_value"])
    scale = {"units": 1, "thousands": 1e3, "millions": 1e6, "billions": 1e9}
    ok = 0
    for r in man.itertuples():
        got = q("""SELECT value_as_reported FROM financial_facts
                   WHERE ticker = ? AND fiscal_year = ? AND metric = ?""",
                (r.ticker, int(r.fiscal_year), r.metric))
        want = r.printed_value * scale[r.scale]
        hit = len(got) == 1 and abs(got.iloc[0, 0] - want) <= 0.5 * scale[r.scale]
        ok += hit
        if not hit:
            print(f"  MISMATCH {r.ticker} FY{r.fiscal_year} {r.metric}: "
                  f"want {want:,.0f}, got {got.values.ravel().tolist()}")
    print(f"Anchors: {ok}/{len(man)} hand-checked values match in the database")

nvda = q("""SELECT gross_margin, operating_margin, free_cash_flow FROM v_ratios
            WHERE ticker = 'NVDA' AND fiscal_year = 2025""").iloc[0]
assert abs(nvda["gross_margin"] - 97858 / 130497) < 1e-4, "v_ratios gross margin is wrong"
print(f"Views: NVDA FY2025 gross margin {nvda['gross_margin']:.1%}, operating margin "
      f"{nvda['operating_margin']:.1%}, FCF ${nvda['free_cash_flow'] / 1e9:,.1f}B")

"""## 6. Query templates

The quantitative path fills these from the router's JSON (D-10) - parameterised, never
free-text SQL, so the LLM chooses WHAT to ask for but never writes the arithmetic.
Years are calendar years; results carry fiscal_year and accession_number for citation.
"""

def metric_series(tickers, metric, start_year, end_year):
    """A stored metric for some companies over a calendar-year range."""
    marks = ",".join("?" * len(tickers))
    return q(f"""
        SELECT f.ticker, f.calendar_year, f.fiscal_year, f.value, f.unit,
               f.restated, f.derived, f.note, f.accession_number, fl.doc_url
        FROM financial_facts f JOIN filings fl USING (accession_number)
        WHERE f.ticker IN ({marks}) AND f.metric = ?
          AND f.calendar_year BETWEEN ? AND ?
        ORDER BY f.ticker, f.calendar_year""",
        (*tickers, metric, start_year, end_year))



RATIO_METRICS = [m for m, _, src, _ in METRICS if src == "view"]

def ratio_series(tickers, ratio, start_year, end_year):
    """A computed ratio (margins, FCF) over a calendar-year range."""
    assert ratio in RATIO_METRICS, f"unknown ratio {ratio}"   # column name is whitelisted
    marks = ",".join("?" * len(tickers))
    return q(f"""
        SELECT ticker, calendar_year, fiscal_year, {ratio} AS value, accession_number
        FROM v_ratios
        WHERE ticker IN ({marks}) AND calendar_year BETWEEN ? AND ?
        ORDER BY ticker, calendar_year""",
        (*tickers, start_year, end_year))


print("\nExample - revenue, NVDA vs AMD, calendar 2022-2025 ($B):")
ex = metric_series(["NVDA", "AMD"], "revenue", 2022, 2025)
print(ex.assign(value=(ex["value"] / 1e9).round(1))
        [["ticker", "calendar_year", "fiscal_year", "value"]].to_string(index=False))

print("\nExample - operating margin trend, MSFT / GOOGL / META, calendar 2023-2025:")
ex = ratio_series(["MSFT", "GOOGL", "META"], "operating_margin", 2023, 2025)
print(ex.assign(value=ex["value"].map("{:.1%}".format))
        [["ticker", "calendar_year", "fiscal_year", "value"]].to_string(index=False))

conn.close()

"""## 7. Copy the finished database to Drive (Colab only)

Only now, with every write flushed and the connection closed, is the file safe to copy
to Drive. Downloading it straight after a build that ran ON Drive gives an empty file.
"""

if IN_COLAB:
    shutil.copy(DB_BUILD, DB_PATH)
    print(f"Copied to {DB_PATH} ({os.path.getsize(DB_PATH) / 1e6:.2f} MB) - "
          f"download it from Drive, or from the Colab file browser at {DB_BUILD}")
