# -*- coding: utf-8 -*-
"""Path_B_Financials.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 4 / Path B: XBRL companyfacts -> tidy financial facts table (destined for SQL).

Reads  : filings_10k_10yr.csv   (the index built by ingestion_pipeline.py)
Writes : financials_long.csv    (one row per company x period x metric)

You do NOT parse numbers out of the 10-K HTML. SEC serves clean structured
financials from a separate endpoint, and this is it.

Colab: runs top-to-bottom.
"""

"""## 0. Imports"""

import requests
import pandas as pd
import time

"""## 1. Config"""

HEADERS      = {"User-Agent": "Student mokshgoelwork@gmail.com"}
FACTS_BASE   = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
INDEX_CSV    = "filings_10k_10yr.csv"
OUTPUT_CSV   = "financials_long.csv"
REQUEST_PAUSE = 0.2

# Annual durations only. 52/53-week filers land on 363-371 days, calendar-year
# filers on 365-366, so this band accepts every annual period and rejects the
# quarterly (90) and cumulative half/three-quarter (181, 272) rows.
ANNUAL_MIN_DAYS, ANNUAL_MAX_DAYS = 350, 380

# Metric -> ordered list of XBRL tags, most-preferred first. The first tag that has
# a value for a period wins, and the tag actually used is recorded per row.
#
# ONLY TOTALS BELONG HERE. SalesRevenueGoodsNet and SalesRevenueServicesNet are
# deliberately excluded: for AMZN they sum exactly to SalesRevenueNet, so including
# them would let a component masquerade as the total. See NOTES.md I-8.
CONCEPTS = {
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",   # ASC 606, post-2018
        "Revenues",
        "SalesRevenueNet",                                       # ASC 605, pre-2018
    ],
    "cost_of_revenue":     ["CostOfRevenue", "CostOfGoodsAndServicesSold"],
    "gross_profit":        ["GrossProfit"],
    "operating_income":    ["OperatingIncomeLoss"],
    "net_income":          ["NetIncomeLoss"],
    "rnd_expense":         ["ResearchAndDevelopmentExpense"],
    "assets":              ["Assets"],
    "liabilities":         ["Liabilities"],
    "stockholders_equity": ["StockholdersEquity"],
    "cash_from_ops":       ["NetCashProvidedByUsedInOperatingActivities"],
}

"""## 2. Load the filings index

The index is the spine: it supplies the CIKs to fetch (including AVGO's predecessor)
and the `report_date` values that period ends are matched against.
"""

# dtype matters - without it cik_padded loses its leading zeros. NOTES.md O-6.
index = pd.read_csv(INDEX_CSV, dtype={"cik_padded": str, "accession_number": str},
                    parse_dates=["report_date", "filing_date"])
print(f"Index: {len(index)} filings, {index['ticker'].nunique()} companies, "
      f"{index['cik_padded'].nunique()} CIKs to fetch")

"""## 3. Helper functions"""

def get_companyfacts(cik_padded):
    """Fetch one company's full XBRL fact set."""
    for attempt in range(3):
        try:
            r = requests.get(FACTS_BASE.format(cik=cik_padded), headers=HEADERS, timeout=60)
            r.raise_for_status()
            time.sleep(REQUEST_PAUSE)
            return r.json()
        except requests.exceptions.RequestException as e:
            print(f"    [retry {attempt + 1}/3] {e}")
            time.sleep(2 ** attempt)
    return None


def extract_concept(facts, tag, unit="USD"):
    """All annual 10-K values for one XBRL tag, one row per period end.

    Three things this has to survive:

    1. Missing keys. No company reports every concept, and units vary
       (USD / shares / USD-per-shares), so every level is guarded.

    2. `fy` and `fp` describe the FILING, not the period. A value carrying
       fy=2026, fp=FY can be FY2025 data appearing as a comparative in the FY2026
       10-K. Filtering on fy/fp is therefore wrong - the period is identified by
       `end`, and `days` is what isolates annual figures.

    3. Re-reporting. The same period appears in several filings. We keep the
       EARLIEST 10-K reporting of it, because later filings are sometimes LESS
       precise, not more: NVDA restated 439,990,000 as 440,000,000 when it moved
       from thousands to millions. Earliest is also the filing whose narrative text
       Path A indexes, so the number and the commentary come from one document.
    """
    node = facts.get("facts", {}).get("us-gaap", {}).get(tag)
    if node is None:
        return None
    if unit not in node.get("units", {}):
        return None

    df = pd.DataFrame(node["units"][unit])
    if df.empty or "end" not in df.columns:
        return None

    df["end"] = pd.to_datetime(df["end"])

    if "start" in df.columns:                      # duration concept (income/cash flow)
        df = df[df["start"].notna()].copy()
        df["start"] = pd.to_datetime(df["start"])
        days = (df["end"] - df["start"]).dt.days
        df = df[days.between(ANNUAL_MIN_DAYS, ANNUAL_MAX_DAYS)]
    # instant concepts (Assets, Liabilities, StockholdersEquity) have no start - a
    # balance-sheet value is a point in time, so there is no duration to filter on.

    df = df[df["form"] == "10-K"]
    if df.empty:
        return None

    df = df.sort_values("filed").drop_duplicates(subset="end", keep="first")
    return df[["end", "val", "accn", "filed", "frame"]]


def resolve_metric(facts, tag_list, unit="USD"):
    """Coalesce a metric across its candidate tags, in priority order.

    Returns one row per period with the value and the tag that supplied it, plus a
    flag where a lower-priority tag reports a DIFFERENT value for the same period.
    That is not noise: MSFT FY2016 revenue is 91,154M under the ASC 606 tag and
    85,320M under the old ASC 605 tag - two accounting bases, both correct under
    their own standard. See NOTES.md I-9.
    """
    frames = {}
    for tag in tag_list:
        got = extract_concept(facts, tag, unit)
        if got is not None:
            frames[tag] = got.set_index("end")

    if not frames:
        return None

    out = []
    all_ends = sorted(set().union(*[set(f.index) for f in frames.values()]))
    for end in all_ends:
        chosen = None
        values_seen = {}
        for tag in tag_list:                       # priority order
            f = frames.get(tag)
            if f is not None and end in f.index:
                row = f.loc[end]
                values_seen[tag] = row["val"]
                if chosen is None:
                    chosen = (tag, row)
        tag, row = chosen
        distinct = len(set(values_seen.values()))
        out.append({
            "period_end":   end,
            "value":        row["val"],
            "concept_used": tag,
            "accn":         row["accn"],
            "filed":        row["filed"],
            "sec_frame":    row["frame"],
            "tag_conflict": distinct > 1,
            "alt_values":   "; ".join(f"{k}={v:.0f}" for k, v in values_seen.items())
                            if distinct > 1 else "",
        })
    return pd.DataFrame(out)

"""## 4. Main loop - one fetch per CIK, all metrics extracted from it"""

targets = index[["ticker", "cik_padded", "company"]].drop_duplicates()
records = []

for t in targets.itertuples(index=False):
    facts = get_companyfacts(t.cik_padded)
    if facts is None:
        print(f"{t.ticker} CIK{t.cik_padded}: FETCH FAILED")
        continue

    found = []
    for metric, tag_list in CONCEPTS.items():
        res = resolve_metric(facts, tag_list)
        if res is None:
            continue
        res["ticker"] = t.ticker
        res["cik_padded"] = t.cik_padded
        res["metric"] = metric
        records.append(res)
        found.append(f"{metric}:{len(res)}")

    print(f"{t.ticker} CIK{t.cik_padded}: {len(found)}/{len(CONCEPTS)} metrics | "
          f"{', '.join(found)}")

facts_long = pd.concat(records, ignore_index=True)
print(f"\nRaw extracted facts: {len(facts_long):,}")

"""## 5. Join to the index - this is what ties SQL to the vector store

A financial value is only useful if it can be tied to the filing it came from. The
join is on (ticker, period_end == report_date): companyfacts' period end is the same
date the submissions API reports as the filing's period. That join is what carries
`fiscal_year`, `calendar_year` and `accession_number` onto every number, so the
quantitative answer and the narrative passage can be traced to one document.

It also scopes the output to the pinned window for free - anything outside
calendar 2016-2025 has no matching index row and drops out.
"""

joined = facts_long.merge(
    index[["ticker", "cik_padded", "company", "fiscal_year", "calendar_year",
           "report_date", "accession_number", "predecessor_cik"]],
    left_on=["ticker", "cik_padded", "period_end"],
    right_on=["ticker", "cik_padded", "report_date"],
    how="inner",
)

print(f"Facts joined to a filing: {len(joined):,} "
      f"({len(joined) / len(facts_long) * 100:.1f}% of raw)")

financials = joined[[
    "ticker", "company", "cik_padded", "predecessor_cik",
    "metric", "value", "concept_used",
    "fiscal_year", "calendar_year", "period_end",
    "accession_number", "filed", "sec_frame", "tag_conflict", "alt_values",
]].sort_values(["ticker", "calendar_year", "metric"]).reset_index(drop=True)

"""## 6. Sanity checks"""

print("Metric coverage - company x calendar years present (10 = full, PLTR maxes at 6):")
cov = financials.pivot_table(index="ticker", columns="metric",
                             values="calendar_year", aggfunc="nunique", fill_value=0)
print(cov.to_string())

print("\nSEC's own `frame` vs our calendar_year (independent check on FISCAL_CALENDAR):")
fr = financials[financials["sec_frame"].notna()].copy()
fr["frame_year"] = fr["sec_frame"].str.extract(r"CY(\d{4})").astype(float)
fr = fr[fr["sec_frame"].str.match(r"^CY\d{4}$", na=False)]
if len(fr):
    agree = (fr["frame_year"] == fr["calendar_year"]).mean()
    print(f"  {len(fr)} rows carry a clean CY frame | agreement with calendar_year: {agree:.1%}")
    bad = fr[fr["frame_year"] != fr["calendar_year"]]
    if len(bad):
        print(bad[["ticker", "calendar_year", "sec_frame", "metric"]].head(10).to_string(index=False))

print("\nPeriods where a lower-priority tag disagreed (accounting-basis changes):")
conf = financials[financials["tag_conflict"]]
print(f"  {len(conf)} rows across {conf['ticker'].nunique()} companies")
if len(conf):
    print(conf[["ticker", "calendar_year", "metric", "value", "concept_used"]]
          .head(10).to_string(index=False))

print("\nNulls:")
print(financials.isna().sum().to_string())

"""## 7. Write"""

financials.to_csv(OUTPUT_CSV, index=False)
print(f"\nWrote {len(financials):,} rows -> {OUTPUT_CSV}")
financials.head(12)
