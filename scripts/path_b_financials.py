# -*- coding: utf-8 -*-
"""Path_B_Financials.ipynb

SEC EDGAR ingestion pipeline - Capstone
Step 4 / Path B: XBRL companyfacts -> tidy financial facts table (destined for SQL).

Reads  : filings_10k_10yr.csv   (the index built by ingestion_pipeline.py)
Writes : financials_long.csv    (one row per company x filing x metric)
         ground_truth_report.csv

You do NOT parse numbers out of the 10-K HTML. SEC serves clean structured
financials from a separate endpoint, and this is it.

Every figure carries TWO values (NOTES.md D-17):
  value_as_reported - what the period's OWN 10-K printed. Matches the text Path A quotes.
  value             - the LATEST figure for that period, from any later 10-K's comparatives.
                      Restated comparatives make this a consistent series for trends.
`restated` flags rows where the two differ beyond rounding.

Colab: runs top-to-bottom. Set DATA_DIR to a Google Drive folder.
"""

"""## 0. Imports"""

import json
import os
import re
import time
import xml.etree.ElementTree as ET
from html import unescape

import numpy as np
import pandas as pd
import requests

"""## 1. Config"""

# Every input and output lives in DATA_DIR. In Colab that is a Google Drive folder, so
# files (and the SEC download cache) survive a runtime reset; locally, the project folder.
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

HEADERS       = {"User-Agent": "Student mokshgoelwork@gmail.com"}
FACTS_BASE    = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
ARCHIVES_BASE = "https://www.sec.gov/Archives/edgar/data"
REQUEST_PAUSE = 0.2

INDEX_CSV      = os.path.join(DATA_DIR, "filings_10k_10yr.csv")
OUTPUT_CSV     = os.path.join(DATA_DIR, "financials_long.csv")
GT_REPORT_CSV  = os.path.join(GT_DIR, "ground_truth_report.csv")
MANUAL_GT_CSV  = os.path.join(GT_DIR, "ground_truth_manual.csv")
# Raw SEC downloads. Re-runs read from here instead of re-fetching; delete to refresh.
CACHE_DIR      = os.path.join(DATA_DIR, "cache")

# Reproducibility pin for the LATEST value (same lesson as I-6). New 10-Ks keep adding
# restated comparatives, so "latest" drifts over time unless it is pinned. Facts filed
# after this date are ignored. Move it deliberately, like END_YEAR.
AS_OF_DATE = pd.Timestamp("2026-09-21")

FORMS = {"10-K"}      # 10-K/A excluded (D-5 stands; only 2 in the window)

# Annual durations only. 52/53-week filers land on 363-371 days, calendar-year
# filers on 365-366, so this band accepts every annual period and rejects the
# quarterly (90) and cumulative half/three-quarter (181, 272) rows.
ANNUAL_MIN_DAYS, ANNUAL_MAX_DAYS = 350, 380

# Metric definitions. `tags`: XBRL tags that report the metric as a TOTAL, most
# preferred first - each filing uses the highest-priority tag IT reported, so a company
# switching tags between years is handled per filing (NOTES.md I-11). `derive`: a
# formula over metrics defined ABOVE it, used only for filings no tag covers (row flagged
# `derived`). An operand ending in "?" counts as 0 when missing. `internal` metrics are
# building blocks for formulas and checks, not written out.
#
# ONLY TOTALS BELONG IN `tags`. SalesRevenueGoodsNet / SalesRevenueServicesNet are
# deliberately excluded: for AMZN they sum exactly to SalesRevenueNet, so including
# them would let a component masquerade as the total. See NOTES.md I-9.
METRICS = {
    # --- income statement -------------------------------------------------------
    "revenue": {"tags": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",   # ASC 606, post-2018
        "Revenues",
        "SalesRevenueNet",                                       # ASC 605, pre-2018
        "RevenueFromContractWithCustomerIncludingAssessedTax",
    ]},
    "cost_of_revenue": {"tags": ["CostOfRevenue", "CostOfGoodsAndServicesSold",
                                 "CostOfGoodsSold"]},             # pre-2018 name
    "gross_profit": {"tags": ["GrossProfit"],
                     "derive": ("sub", ["revenue", "cost_of_revenue"])},
    "rnd_expense": {"tags": ["ResearchAndDevelopmentExpense",
                             "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"]},
    "_sales_marketing": {"tags": ["SellingAndMarketingExpense", "MarketingExpense"],
                         "internal": True},
    "_g_and_a": {"tags": ["GeneralAndAdministrativeExpense"], "internal": True},
    "sga": {"tags": ["SellingGeneralAndAdministrativeExpense"],
            "derive": ("add", ["_sales_marketing", "_g_and_a"])},
    "operating_income": {"tags": ["OperatingIncomeLoss"]},
    # ProfitLoss INCLUDES noncontrolling interests - a fallback, visible in concept_used
    "net_income": {"tags": ["NetIncomeLoss", "ProfitLoss"]},
    "eps_diluted": {"tags": ["EarningsPerShareDiluted"], "unit": "USD/shares"},
    "diluted_shares": {"tags": ["WeightedAverageNumberOfDilutedSharesOutstanding"],
                       "unit": "shares"},
    # --- cash flow --------------------------------------------------------------
    "cash_from_ops": {"tags": ["NetCashProvidedByUsedInOperatingActivities",
                               "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]},
    "capex": {"tags": ["PaymentsToAcquirePropertyPlantAndEquipment",
                       "PaymentsToAcquireProductiveAssets"]},
    "sbc": {"tags": ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"]},
    # --- balance sheet (instants) ------------------------------------------------
    "assets": {"tags": ["Assets"]},
    "cash": {"tags": ["CashAndCashEquivalentsAtCarryingValue"]},
    "inventory": {"tags": ["InventoryNet"]},
    "long_term_debt": {"tags": ["LongTermDebtNoncurrent",
                                "LongTermDebtAndCapitalLeaseObligations",
                                "LongTermNotesPayable"]},
    "stockholders_equity": {"tags": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ]},
    "_parent_equity": {"tags": ["StockholdersEquity"], "internal": True},
    "_minority_interest": {"tags": ["MinorityInterest"], "internal": True},
    "_equity_total": {"tags": [
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
        "derive": ("add", ["_parent_equity", "_minority_interest?"]), "internal": True},
    # temporary ("mezzanine") equity = the parent's part + redeemable NCI, when no total
    "_temp_equity_parent": {"tags": ["TemporaryEquityCarryingAmountAttributableToParent",
                                     "TemporaryEquityValueExcludingAdditionalPaidInCapital"],
                            "internal": True},
    "_redeemable_nci": {"tags": ["RedeemableNoncontrollingInterestEquityCarryingAmount",
                                 "RedeemableNoncontrollingInterestEquityPreferredCarryingAmount",
                                 "RedeemableNoncontrollingInterestEquityCommonCarryingAmount"],
                        "internal": True},
    "_temporary_equity": {"tags": [
        "TemporaryEquityCarryingAmountIncludingPortionAttributableToNoncontrollingInterest"],
        "derive": ("add", ["_temp_equity_parent?", "_redeemable_nci?"]), "internal": True},
    "_liabilities_and_equity": {"tags": ["LiabilitiesAndStockholdersEquity"],
                                "internal": True},
    "liabilities": {"tags": ["Liabilities"],
                    "derive": ("sub", ["_liabilities_and_equity", "_equity_total",
                                       "_temporary_equity?"])},
}

# Caveats a reader of the number must see. Documentation, not logic.
METRIC_NOTES = {
    ("AMZN", "gross_profit"): "derived; Amazon's cost of sales excludes fulfillment and "
                              "technology costs, so this is not comparable to peers",
    ("AMZN", "rnd_expense"):  "not reported; R&D sits inside 'Technology and infrastructure'",
    ("ORCL", "cost_of_revenue"): "sum of Oracle's cloud/license-support, hardware and services "
                                 "expense lines (company-specific tags) - Oracle reports no total",
    ("ORCL", "gross_profit"): "derived from the summed cost of revenue",
    ("GOOGL", "diluted_shares"): "reported per share class before FY2022; no consolidated total",
    ("GOOGL", "eps_diluted"): "per-share-class EPS before FY2022; later filings give one figure",
}

# Company-specific ("extension") tags. companyfacts carries only standard taxonomies, so
# these are read from each filing's own XBRL instance. This is the one place a per-company
# mapping is unavoidable: an extension tag's meaning is only known by reading the statement
# it sits on. Each entry is a list of PARTS, summed; each part lists alternative names
# (companies rename lines). Every part must be present, so a partial sum is never emitted.
# Used only when no standard tag covers the filing. Found via check [8] in section 6.
EXTENSION_TAGS = {
    ("ORCL", "cost_of_revenue"): [
        ["CloudAndSoftwareExpenses", "CloudServicesAndLicenseSupportExpenses"],
        ["HardwareExpenses"],
        ["ServicesExpense"],
    ],
    ("NVDA", "capex"): [["PurchasesOfPropertyAndEquipmentAndIntangibleAssets"]],
}

# Standard tags a company used for something OTHER than the metric's meaning. Each entry
# must be justified by a failed identity check (section 6, [6]) - never added on a hunch.
EXCLUDE_TAGS = {
    # FY2017-18 GrossProfit = 23,017M / 24,287M vs revenue - cost of revenue = 30,340M /
    # 31,323M. Oracle presents no gross-profit line; the tag comes from a note.
    ("ORCL", "gross_profit"): ["GrossProfit"],
}

# When a company has no value for a metric, list the tags it DOES report that look
# related, so the tag list can be extended deliberately (new-company onboarding).
DISCOVER = {
    "cost_of_revenue": r"^Cost", "gross_profit": r"GrossProfit",
    "rnd_expense": r"Research|Technology", "sga": r"Selling|Marketing|GeneralAndAdmin",
    "net_income": r"NetIncomeLoss|ProfitLoss", "eps_diluted": r"EarningsPerShare",
    "diluted_shares": r"Diluted", "capex": r"PaymentsToAcquire", "sbc": r"ShareBased",
    "cash": r"^Cash", "inventory": r"Inventor", "long_term_debt": r"LongTermDebt|Notes",
    "stockholders_equity": r"StockholdersEquity", "liabilities": r"^Liabilities",
}

"""## 2. Load the filings index

The index is the spine: it supplies the CIKs to fetch (including AVGO's predecessor)
and, per filing, the accession number and period end every figure is resolved against.
"""

# dtype matters - without it cik_padded loses its leading zeros. NOTES.md O-6.
index = pd.read_csv(INDEX_CSV, dtype={"cik_padded": str, "accession_number": str},
                    parse_dates=["report_date", "filing_date"])
print(f"Index: {len(index)} filings, {index['ticker'].nunique()} companies, "
      f"{index['cik_padded'].nunique()} CIKs to fetch")

"""## 3. Helper functions"""

def http_get(url, timeout=60):
    """GET with a polite pause and 3 retries. Returns the response, or None."""
    for attempt in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            time.sleep(REQUEST_PAUSE)
            return r
        except requests.exceptions.RequestException as e:
            print(f"    [retry {attempt + 1}/3] {e}")
            time.sleep(2 ** attempt)
    return None


def cached(path, fetch):
    """Return the bytes at `path`, calling fetch() and saving the result on a miss."""
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    content = fetch()
    if content is not None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
    return content


def get_companyfacts(cik_padded):
    """One company's full XBRL fact set (~1-5 MB JSON), cached on disk."""
    def fetch():
        r = http_get(FACTS_BASE.format(cik=cik_padded))
        return r.content if r is not None else None
    raw = cached(os.path.join(CACHE_DIR, "companyfacts", f"CIK{cik_padded}.json"), fetch)
    return json.loads(raw) if raw is not None else None


def majority_calendar_year(start, end):
    """Calendar year holding the majority of a period's days - same rule as
    ingestion_pipeline.py (D-16). Exact ties go to the start year."""
    start, end = pd.to_datetime(start), pd.to_datetime(end)
    jan1 = pd.to_datetime(end.dt.year.astype(str) + "-01-01")
    days_in_end_year = (end - start.where(start > jan1, jan1)).dt.days + 1
    total_days = (end - start).dt.days + 1
    return pd.Series(np.where(2 * days_in_end_year > total_days,
                              end.dt.year, end.dt.year - 1), index=end.index)


def tag_facts(fact_sets, tag, unit):
    """Every annual 10-K fact for one tag, across all of a ticker's CIKs.

    NOT deduplicated. Each filing that reports a period keeps its own row, because
    both the period's own figure (as reported) and the most recent one (latest) are
    needed. Pooling across CIKs lets AVGO's predecessor-era periods pick up the
    restated comparatives the successor entity filed later.

    `fy`/`fp` describe the FILING, not the period (I-7): the period is identified by
    `end`, annual durations by `days`. `fy` is kept only to verify fiscal_year.
    """
    rows = []
    for fs in fact_sets:
        node = fs.get("facts", {}).get("us-gaap", {}).get(tag)
        if node and unit in node.get("units", {}):
            rows.extend(node["units"][unit])
    if not rows:
        return None

    df = pd.DataFrame(rows)
    df = df[df["form"].isin(FORMS)].copy()
    df["end"] = pd.to_datetime(df["end"])
    df["filed"] = pd.to_datetime(df["filed"])
    df = df[df["filed"] <= AS_OF_DATE]

    if "start" in df.columns and df["start"].notna().any():   # duration: income / cash flow
        df = df[df["start"].notna()].copy()
        df["start"] = pd.to_datetime(df["start"])
        days = (df["end"] - df["start"]).dt.days
        df = df[days.between(ANNUAL_MIN_DAYS, ANNUAL_MAX_DAYS)].copy()
    else:                                  # instant: a balance-sheet point in time
        df["start"] = pd.NaT

    for col in ("fy", "frame"):
        if col not in df.columns:
            df[col] = None
    if df.empty:
        return None
    df["tag"] = tag
    return df[["tag", "start", "end", "val", "accn", "form", "filed", "fy", "frame"]]


XBRLI = "{http://www.xbrl.org/2003/instance}"

def get_instance(cik, accession):
    """The filing's own XBRL instance document: the .xml submitted with pre-2019 filings,
    or SEC's extraction of the inline XBRL (*_htm.xml) for later ones. Cached."""
    acc = accession.replace("-", "")
    folder = f"{ARCHIVES_BASE}/{int(cik)}/{acc}"
    def fetch():
        r = http_get(folder + "/index.json")
        if r is None:
            return None
        items = r.json()["directory"]["item"]
        cands = [i for i in items if i["name"].lower().endswith(".xml") and not re.search(
            r"(_cal|_def|_lab|_pre)\.xml$|^filingsummary\.xml$|^r\d+\.xml$", i["name"].lower())]
        if not cands:
            return None
        cands.sort(key=lambda i: (not i["name"].lower().endswith("_htm.xml"),
                                  -int(i.get("size") or 0)))
        x = http_get(f"{folder}/{cands[0]['name']}")
        return x.content if x is not None else None
    return cached(os.path.join(CACHE_DIR, "instances", f"{acc}.xml"), fetch)


def parse_instance(xml_bytes):
    """Every numeric fact with no dimensions (consolidated totals only), any taxonomy:
    ns / tag / start / end / val. `ns` is "us-gaap", "dei" or "ext" (company-specific)."""
    root = ET.fromstring(xml_bytes)
    ctx = {}
    for c in root.iter(XBRLI + "context"):
        p = c.find(XBRLI + "period")
        dims = (c.find(f"{XBRLI}entity/{XBRLI}segment") is not None
                or c.find(XBRLI + "scenario") is not None)
        start = (p.findtext(XBRLI + "startDate") or "").strip() or None
        end = (p.findtext(XBRLI + "endDate") or p.findtext(XBRLI + "instant") or "").strip()
        ctx[c.get("id")] = (dims, start, end)
    rows = []
    for el in root:
        if not el.tag.startswith("{"):
            continue
        uri, tag = el.tag[1:].split("}")
        c = ctx.get(el.get("contextRef"))
        if c is None or c[0]:
            continue
        ns = ("us-gaap" if "fasb.org/us-gaap" in uri else
              "dei" if "xbrl.sec.gov/dei" in uri else
              "std" if ("fasb.org" in uri or "xbrl.org" in uri or "xbrl.sec.gov" in uri) else "ext")
        try:
            rows.append((ns, tag, c[1], c[2], float((el.text or "").strip())))
        except ValueError:
            continue
    return pd.DataFrame(rows, columns=["ns", "tag", "start", "end", "val"])


def extension_facts(parts, filings_t):
    """Sum company-specific tags into one annual figure per (filing, period), in the same
    shape tag_facts returns, so resolve_tags treats them like any other source."""
    rows = []
    for f in filings_t.itertuples(index=False):
        xml = get_instance(f.cik, f.accession_number)
        if xml is None:
            continue
        inst = parse_instance(xml)
        inst = inst[inst["ns"] == "ext"].copy()
        dur = inst["start"].notna()
        days = (pd.to_datetime(inst["end"]) - pd.to_datetime(inst["start"])).dt.days
        inst = inst[~dur | days.between(ANNUAL_MIN_DAYS, ANNUAL_MAX_DAYS)]
        for (start, end), g in inst.groupby(["start", "end"], dropna=False):
            vals = dict(zip(g["tag"], g["val"]))
            used = [next((n for n in names if n in vals), None) for names in parts]
            if None in used:
                continue                       # a missing part -> no figure, never partial
            rows.append(dict(tag="ext:" + "+".join(used), start=pd.to_datetime(start),
                             end=pd.to_datetime(end), val=sum(vals[n] for n in used),
                             accn=f.accession_number, form="10-K", filed=f.filing_date,
                             fy=None, frame=None))
    return pd.DataFrame(rows) if rows else None


def trailing_zeros(v, cap=6):
    """Rounding precision of a reported figure: 440,000,000 -> 6 (millions, capped)."""
    v, n = int(round(abs(v))), 0
    while v and v % 10 == 0 and n < cap:
        v, n = v // 10, n + 1
    return n


def same_figure(a, b, unit):
    """True if a and b are the same figure at different precision (I-8).

    NVDA reported 439,990,000 in one filing and 440,000,000 in a later one - a move
    from thousands to millions, not a restatement. Rounding is capped at millions so a
    number that merely ends in zeros cannot swallow a real difference.
    """
    if pd.isna(a) or pd.isna(b):
        return False
    if a == b:
        return True
    if unit == "USD/shares":
        return abs(a - b) < 0.005
    return abs(a - b) <= 0.5 * 10 ** max(trailing_zeros(a), trailing_zeros(b))


def resolve_tags(fact_sets, tags, unit, filings_t, extra=None):
    """One row per index filing: the metric's as-reported and latest values.

    as reported : the filing's OWN figure for its own period, under the highest-priority
                  tag THAT filing used. Resolving per filing is what makes tag switches
                  harmless (I-11), and it fixes the provenance bug (I-10): the value can
                  only come from the filing the row is attributed to.
    latest      : the preferred concept first, then the most recently filed figure for it
                  (so a fallback tag like ProfitLoss never displaces NetIncomeLoss just by
                  being newer). If an older filing reported the same figure more precisely,
                  that one is kept (I-8).
    extra       : extension-tag facts (lowest priority), from extension_facts().
    """
    frames = [f for f in (tag_facts(fact_sets, t, unit) for t in tags) if f is not None]
    if extra is not None and len(extra):
        frames.append(extra)
    if not frames:
        return pd.DataFrame()
    pool = pd.concat(frames, ignore_index=True)
    pool["priority"] = pool["tag"].map({t: i for i, t in enumerate(tags)}).fillna(len(tags))

    out = []
    for f in filings_t.itertuples(index=False):
        at_end = pool[pool["end"] == f.report_date]
        if at_end.empty:
            continue
        rec = dict(accession_number=f.accession_number, value_as_reported=np.nan,
                   concept_as_reported=None, period_start=pd.NaT, fy_xbrl=np.nan,
                   tag_conflict=False, alt_values="")

        own = at_end[at_end["accn"] == f.accession_number].sort_values("priority")
        if len(own):
            top = own.iloc[0]
            rec.update(value_as_reported=float(top["val"]), concept_as_reported=top["tag"],
                       period_start=top["start"], fy_xbrl=top["fy"])
            # Two total tags disagreeing INSIDE one filing (e.g. both accounting bases
            # shown in the adoption year) - kept visible, not resolved silently.
            alts = own[~own["val"].apply(lambda v: same_figure(v, top["val"], unit))]
            if len(alts):
                rec["tag_conflict"] = True
                rec["alt_values"] = "; ".join(
                    f"{r.tag}={r.val:.0f}" for r in alts.drop_duplicates("tag").itertuples())

        latest = at_end.sort_values(["priority", "filed"], ascending=[True, False]).iloc[0]
        best = latest
        if unit != "USD/shares":
            same = at_end[at_end["val"].apply(lambda v: same_figure(v, latest["val"], unit))].copy()
            same["prec"] = same["val"].apply(trailing_zeros)
            # most precise wins; among equals, cite the period's own 10-K so the source
            # only points elsewhere when the figure genuinely changed or got more precise
            same["own"] = same["accn"] == f.accession_number
            best = same.sort_values(["prec", "own", "filed", "priority"],
                                    ascending=[True, False, False, True]).iloc[0]
        # D-48: `source_accn` is the NEWEST filing carrying the headline value; this is the
        # FIRST one to carry it - where the figure we store entered the record. The two
        # differ only when a later filing reprints the figure unchanged. "The filing that
        # restated it" would be ambiguous (one figure in the corpus was restated twice),
        # whereas "the first filing to carry the value we store" is exact for every fact.
        carries = at_end[at_end["val"].apply(lambda v: same_figure(v, best["val"], unit))]
        first = carries.sort_values(["filed", "priority"]).iloc[0]
        frame = at_end["frame"].dropna()
        rec.update(value_latest=float(best["val"]), concept_used=best["tag"],
                   source_accn=best["accn"], source_form=best["form"],
                   source_filed=best["filed"], restated_in=first["accn"],
                   restated_in_filed=first["filed"],
                   sec_frame=frame.iloc[0] if len(frame) else None)
        out.append(rec)
    return pd.DataFrame(out)


def detect_splits(fact_sets):
    """Stock splits, found in the data rather than configured (D-18).

    A later 10-K restates per-share figures for a split - but only for the 2-3 years it
    presents, so older periods keep the pre-split basis. When two filings report the SAME
    period with diluted shares (or EPS, inverted) in a clean integer ratio, a split
    happened between them. Returns one event per split: (last filing date before it,
    first filing date after it, factor). Reverse splits give a factor below 1.
    """
    seen = []
    for tag, unit, power in [("WeightedAverageNumberOfDilutedSharesOutstanding", "shares", 1),
                             ("EarningsPerShareDiluted", "USD/shares", -1)]:
        df = tag_facts(fact_sets, tag, unit)
        if df is None:
            continue
        for _, g in df.sort_values("filed").drop_duplicates(["end", "accn"]).groupby("end"):
            for a, b in zip(g.itertuples(), g.iloc[1:].itertuples()):
                if a.val == 0 or b.val == 0 or np.sign(a.val) != np.sign(b.val):
                    continue
                r = (b.val / a.val) ** power
                n = round(r if r >= 1 else 1 / r)
                # >= 1000 is a units error (shares tagged in thousands), not a split -
                # NVDA's 2011 filings show exactly that
                if 2 <= n < 1000 and abs((r if r >= 1 else 1 / r) / n - 1) < 0.03:
                    seen.append((a.filed, b.filed, n if r >= 1 else 1 / n))
    events = []                                  # merge brackets of the same split
    for before, after, factor in sorted(seen):
        if events and events[-1][2] == factor and before < events[-1][1]:
            b0, a0, _ = events[-1]
            events[-1] = (max(b0, before), min(a0, after), factor)
        else:
            events.append((before, after, factor))
    return events


def derive_metric(results, formula, accessions):
    """Combine already-resolved metrics filing by filing, for both value columns.

    As-reported operands all come from the same filing, so a derived as-reported value
    is still internally consistent. The headline value is a different matter: each operand
    contributes ITS newest figure, which may come from a different filing, so provenance
    follows the newest operand and every operand's filing is recorded beside it (O-23).
    """
    op, operands = formula
    as_rep = latest = meta = None
    used = {}                               # operand name -> its reindexed frame
    for i, o in enumerate(operands):
        name, optional = o.rstrip("?"), o.endswith("?")
        r = results.get(name)
        if r is None or r.empty:
            if optional:
                continue
            return pd.DataFrame()
        r = r.set_index("accession_number").reindex(accessions)
        a, l = r["value_as_reported"].astype(float), r["value_latest"].astype(float)
        if optional:
            a, l = a.fillna(0.0), l.fillna(0.0)
        sign = 1 if (i == 0 or op == "add") else -1
        as_rep = sign * a if as_rep is None else as_rep + sign * a
        latest = sign * l if latest is None else latest + sign * l
        meta = r if meta is None else meta
        used[name] = r
    if as_rep is None:                      # every operand optional and absent
        return pd.DataFrame()

    label ="derived: " + (" + " if op == "add" else " - ").join(o.rstrip("?") for o in operands)
    out = pd.DataFrame({"accession_number": accessions,
                        "value_as_reported": as_rep.values, "value_latest": latest.values})
    out["concept_as_reported"] = np.where(out["value_as_reported"].notna(), label, None)
    out["concept_used"] = label
    for c in ["period_start", "fy_xbrl", "sec_frame"]:
        out[c] = meta[c].values

    # O-23: the sum moves when ANY operand is restated, so the first operand's filing is
    # not the provenance - the newest operand's is. `component_accns` keeps all of them,
    # because a derived figure is only as citable as its least citable input.
    filed = {n: pd.to_datetime(d["source_filed"], errors="coerce") for n, d in used.items()}
    newest = []                             # the operand whose source filing is latest
    for a in accessions:
        dated = [(filed[n].loc[a], n) for n in used if pd.notna(filed[n].loc[a])]
        newest.append(max(dated)[1] if dated else None)
    for c in ["source_accn", "source_form", "source_filed"]:
        out[c] = [used[n][c].loc[a] if n else meta[c].loc[a]
                  for a, n in zip(accessions, newest)]
    out["component_accns"] = [
        "; ".join(f"{n}={used[n]['source_accn'].loc[a]}@{filed[n].loc[a]:%Y-%m-%d}"
                  for n in used if pd.notna(used[n]["source_accn"].loc[a])
                  and pd.notna(filed[n].loc[a]))
        for a in accessions]
    out["tag_conflict"], out["alt_values"] = False, ""
    return out[out["value_latest"].notna() | out["value_as_reported"].notna()].reset_index(drop=True)


def fill_from(tag_res, der):
    """Tags first. The formula fills filings no tag covers (derived=True), and fills
    the as-reported value where a filing reported the parts but not the total."""
    if der.empty:
        return tag_res.assign(derived=False) if len(tag_res) else tag_res
    if tag_res.empty:
        return der.assign(derived=True)
    t = tag_res.set_index("accession_number").assign(derived=False)
    d = der.set_index("accession_number")
    new = d.index.difference(t.index)
    if len(new):
        t = pd.concat([t, d.loc[new].assign(derived=True)])
    gap = [a for a in t.index[t["value_as_reported"].isna()]
           if a in d.index and pd.notna(d.at[a, "value_as_reported"])]
    t.loc[gap, "value_as_reported"] = d.loc[gap, "value_as_reported"]
    t.loc[gap, "concept_as_reported"] = d.loc[gap, "concept_as_reported"]
    t.index.name = "accession_number"
    return t.reset_index()

"""## 4. Main loop - fetch each company once, resolve every metric for every filing

Resolution is driven BY THE INDEX: for each 10-K, find its own figures for its own
period end. That is what ties every number to the document Path A will index (D-3,
D-14), and it scopes the output to the pinned window for free.
"""

PUBLIC = [m for m, s in METRICS.items() if not s.get("internal")]
all_rows, fact_store, splits = [], {}, {}

for tk, filings_t in index.groupby("ticker", sort=False):
    fact_sets = []
    for cik in filings_t["cik_padded"].unique():     # AVGO: successor + predecessor
        fs = get_companyfacts(cik)
        if fs is None:
            print(f"{tk} CIK{cik}: FETCH FAILED")
        else:
            fact_sets.append(fs)
    if not fact_sets:
        continue
    fact_store[tk] = fact_sets
    accessions = filings_t["accession_number"].tolist()

    results = {}
    for metric, spec in METRICS.items():
        unit = spec.get("unit", "USD")
        ext = (extension_facts(EXTENSION_TAGS[(tk, metric)], filings_t)
               if (tk, metric) in EXTENSION_TAGS else None)
        tags = [t for t in spec.get("tags", []) if t not in EXCLUDE_TAGS.get((tk, metric), [])]
        res = resolve_tags(fact_sets, tags, unit, filings_t, extra=ext)
        if "derive" in spec:
            res = fill_from(res, derive_metric(results, spec["derive"], accessions))
        elif len(res):
            res = res.assign(derived=False)
        if len(res):
            results[metric] = res.assign(ticker=tk, metric=metric, unit=unit,
                                         internal=spec.get("internal", False))
    all_rows.extend(results.values())
    splits[tk] = detect_splits(fact_sets)

    shown = [f"{m}:{len(results[m])}" for m in PUBLIC if m in results]
    print(f"{tk}: {len(shown)}/{len(PUBLIC)} metrics | {', '.join(shown)}")

facts_all = pd.concat(all_rows, ignore_index=True)
# Only derived rows carry operand provenance; a tagged figure's single source_accn is the
# whole story, so the column is empty for it rather than absent (O-23).
if "component_accns" not in facts_all:
    facts_all["component_accns"] = ""
facts_all["component_accns"] = facts_all["component_accns"].fillna("")
# Mirror image: `restated_in` belongs to tagged figures. A derived total appears in no
# filing, so there is no first filing to carry it - its operands carry their own (D-48).
for c in ("restated_in", "restated_in_filed"):
    if c not in facts_all:
        facts_all[c] = None

"""## 5. Attach filing identity, pick the headline value, derive the period

`value` is the LATEST figure (D-17): restated comparatives put every year of a series
on the same accounting basis, which is what trend and growth questions need.
`value_as_reported` is kept beside it for anything that must match the filing's own
text - the narrative-vs-numbers cross-check in particular.
"""

facts_all = facts_all.merge(
    index[["accession_number", "company", "cik_padded", "predecessor_cik",
           "fiscal_year", "calendar_year", "report_date"]],
    on="accession_number", how="left",
).rename(columns={"report_date": "period_end"})

facts_all["value"] = facts_all["value_latest"].fillna(facts_all["value_as_reported"])

# Stock splits (D-18): put every share count and per-share figure on the basis of the
# latest split. A figure needs a split's factor if it came from a filing made before it.
# Only `value` changes - value_as_reported stays exactly as printed.
print("\nStock splits detected (last filing before -> first filing after, factor):")
for tk, ev in splits.items():
    for before, after, factor in ev:
        print(f"  {tk}: {before.date()} -> {after.date()}  x{factor:g}")
per_share = facts_all["unit"].isin(["shares", "USD/shares"])
src_filed = pd.to_datetime(facts_all["source_filed"])
facts_all["split_factor"] = 1.0
for tk, ev in splits.items():
    for before, after, factor in ev:
        hit = per_share & (facts_all["ticker"] == tk) & (src_filed <= before)
        facts_all.loc[hit, "split_factor"] *= factor
adj = facts_all["split_factor"] != 1
facts_all.loc[adj & (facts_all["unit"] == "shares"), "value"] *= facts_all["split_factor"]
facts_all.loc[adj & (facts_all["unit"] == "USD/shares"), "value"] /= facts_all["split_factor"]
print(f"  {adj.sum()} share / per-share values converted to the latest split basis")

facts_all["restated"] = [
    pd.notna(a) and pd.notna(l) and not same_figure(a, l, u)
    for a, l, u in zip(facts_all["value_as_reported"], facts_all["value_latest"], facts_all["unit"])
]

# The filing's fiscal period, straight from XBRL (D-16): its annual duration facts all
# share one start date. Instants (balance sheet) inherit it - binning them by their own
# end date would put MSFT's June balance sheet and its income statement in different
# calendar years and silently break ratios like ROE.
def _mode(s):
    s = s.dropna()
    return s.mode().iloc[0] if len(s) else np.nan

per_filing = (facts_all.groupby("accession_number")
              .agg(xbrl_start=("period_start", _mode), fy_xbrl=("fy_xbrl", _mode))
              .join(index.set_index("accession_number")
                         [["ticker", "fiscal_year", "calendar_year", "report_date"]]))
per_filing["xbrl_start"] = pd.to_datetime(per_filing["xbrl_start"])
has_start = per_filing["xbrl_start"].notna()
per_filing["calendar_year_xbrl"] = np.nan
per_filing.loc[has_start, "calendar_year_xbrl"] = majority_calendar_year(
    per_filing.loc[has_start, "xbrl_start"], per_filing.loc[has_start, "report_date"])

facts_all["period_start"] = facts_all["accession_number"].map(per_filing["xbrl_start"])
facts_all["note"] = [METRIC_NOTES.get((t, m), "") for t, m in
                     zip(facts_all["ticker"], facts_all["metric"])]

financials = facts_all[~facts_all["internal"]][[
    "ticker", "company", "cik_padded", "predecessor_cik",
    "metric", "unit", "value", "value_as_reported", "restated", "derived", "split_factor",
    "fiscal_year", "calendar_year", "period_start", "period_end", "accession_number",
    "concept_as_reported", "concept_used", "source_accn", "source_filed",
    "restated_in", "restated_in_filed", "component_accns",
    "tag_conflict", "alt_values", "sec_frame", "note",
]].sort_values(["ticker", "calendar_year", "metric"]).reset_index(drop=True)
print(f"\nFinancial facts: {len(financials):,} rows "
      f"({len(PUBLIC)} metrics x {len(index)} filings = {len(PUBLIC) * len(index):,} possible)")

"""## 6. Checks

Every check here is generic - none names a company - so a new ticker is covered the
moment it is added to the index. What they cannot fix automatically they print.
"""

fin = financials
n_filings = index.groupby("ticker").size()
M = lambda v: f"{v / 1e6:,.0f}M" if pd.notna(v) else "-"    # display helper

print("Coverage - filings with a value, per metric x company:")
cov = fin.pivot_table(index="metric", columns="ticker", values="value",
                      aggfunc="count", fill_value=0).reindex(PUBLIC, fill_value=0)
print(cov.to_string())
print("  filings per company: " + ", ".join(f"{t} {n}" for t, n in n_filings.items()))

print("\n[1] Calendar year - XBRL period dates vs the index's 12-month estimate:")
chk = per_filing[has_start]
agree = chk["calendar_year_xbrl"] == chk["calendar_year"]
print(f"  {agree.sum()}/{len(chk)} filings agree "
      f"({(~has_start).sum()} filings had no annual duration fact to date them)")
if (~agree).any():
    print(chk[~agree][["ticker", "xbrl_start", "report_date",
                       "calendar_year", "calendar_year_xbrl"]].to_string())
fr = fin[fin["sec_frame"].fillna("").str.match(r"^CY\d{4}$")]
fr_year = fr["sec_frame"].str[2:].astype(int)
print(f"  SEC's own frame agrees with calendar_year on {(fr_year == fr['calendar_year']).mean():.1%}"
      f" of {len(fr)} rows carrying a CY frame; disagreements by company: "
      f"{fr[fr_year != fr['calendar_year']].groupby('ticker').size().to_dict()}")

print("\n[2] fiscal_year label vs the `fy` XBRL gives the filing's own period:")
lab = per_filing[per_filing["fy_xbrl"].notna()]
lab_ok = lab["fy_xbrl"].astype(int) == lab["fiscal_year"]
print(f"  {lab_ok.sum()}/{len(lab)} filings agree")
if (~lab_ok).any():
    print(lab[~lab_ok][["ticker", "report_date", "fiscal_year", "fy_xbrl"]].to_string())

print("\n[3] Restated - the period's own 10-K and the latest filing disagree beyond rounding:")
rs = fin[fin["restated"]]
print(f"  {len(rs)} rows | by metric: {rs.groupby('metric').size().to_dict()}")
core_rs = rs[rs["metric"].isin(["revenue", "cost_of_revenue", "operating_income", "net_income"])]
if len(core_rs):
    print(core_rs.assign(as_reported=core_rs["value_as_reported"].map(M), latest=core_rs["value"].map(M))
          [["ticker", "calendar_year", "metric", "as_reported", "latest",
            "concept_as_reported", "concept_used"]].to_string(index=False))

print("\n[4] Tag switches in the as-reported series:")
sw = []
for (tk, m), g in fin[fin["concept_as_reported"].notna()].sort_values("calendar_year") \
                     .groupby(["ticker", "metric"]):
    prev = None
    for r in g.itertuples():
        if prev is not None and r.concept_as_reported != prev.concept_as_reported:
            # Did the switch change the number? The prior year's latest value comes from
            # a later filing's comparative, typically under the NEW tag. Same figure ->
            # a relabel; different -> the accounting basis moved (a break in the series).
            sw.append(dict(ticker=tk, metric=m, calendar_year=r.calendar_year,
                           old_tag=prev.concept_as_reported, new_tag=r.concept_as_reported,
                           kind="BASIS CHANGE" if prev.restated else "relabel"))
        prev = r
switches = pd.DataFrame(sw)
print(switches.to_string(index=False) if len(switches) else "  none")

print("\n[5] Provenance:")
no_own = fin[fin["value_as_reported"].isna()]
print(f"  {len(no_own)} rows where the period's own 10-K did not report the metric "
      f"(value exists only in a later filing's comparatives):")
if len(no_own):
    print("  " + str(no_own.groupby(["ticker", "metric"]).size().to_dict()))
elsewhere = fin[fin["source_accn"] != fin["accession_number"]]
print(f"  {len(elsewhere)} rows whose headline value comes from a different filing than the "
      f"period's own ({elsewhere['restated'].sum()} of them restated)")

print("\n[6] Accounting identities (same filing, as reported, 0.1% tolerance):")
wide = facts_all.pivot_table(index="accession_number", columns="metric",
                             values="value_as_reported", aggfunc="first")
wide_derived = facts_all.pivot_table(index="accession_number", columns="metric",
                                     values="derived", aggfunc="first")
col = lambda c: wide[c] if c in wide else pd.Series(np.nan, index=wide.index)
acc_ticker = index.set_index("accession_number")[["ticker", "calendar_year"]]

def identity(name, lhs, rhs):
    both = lhs.notna() & rhs.notna()
    bad = both & ((lhs - rhs).abs() > 0.001 * rhs.abs().clip(lower=1))
    print(f"  {name}: {both.sum() - bad.sum()}/{both.sum()} hold")
    if bad.any():
        print(acc_ticker.loc[bad[bad].index].assign(lhs=lhs[bad].map(M), rhs=rhs[bad].map(M))
              .to_string())

gp_tagged = wide_derived.get("gross_profit", pd.Series(True, index=wide.index)).eq(False)
identity("gross_profit = revenue - cost_of_revenue (tagged gross profit only)",
         col("gross_profit").where(gp_tagged), col("revenue") - col("cost_of_revenue"))
identity("assets = liabilities_and_equity", col("assets"), col("_liabilities_and_equity"))
identity("liabilities + total equity + temporary equity = liabilities_and_equity",
         col("liabilities") + col("_equity_total") + col("_temporary_equity").fillna(0),
         col("_liabilities_and_equity"))

# Same test on the HEADLINE values: catches a tag meaning something else in a year
# whose own filing lacked an operand (how ORCL's note-level GrossProfit was found).
wide = facts_all.pivot_table(index="accession_number", columns="metric",
                             values="value", aggfunc="first")
identity("[headline] gross_profit = revenue - cost_of_revenue (tagged gross profit only)",
         col("gross_profit").where(gp_tagged), col("revenue") - col("cost_of_revenue"))
identity("[headline] assets = liabilities_and_equity", col("assets"),
         col("_liabilities_and_equity"))

print("\n[7] Year-on-year moves over 75% in core series (review list, not necessarily errors):")
core = ["revenue", "cost_of_revenue", "operating_income", "assets", "liabilities",
        "stockholders_equity", "cash_from_ops", "capex", "diluted_shares", "eps_diluted"]
yoy = fin[fin["metric"].isin(core)].sort_values("calendar_year").copy()
yoy["prev"] = yoy.groupby(["ticker", "metric"])["value"].shift()
yoy["pct"] = yoy["value"] / yoy["prev"] - 1
jumps = yoy[(yoy["pct"].abs() > 0.75) & (yoy["prev"] > 0)]
print(jumps[["ticker", "metric", "calendar_year", "prev", "value", "pct", "concept_used"]]
      .assign(pct=jumps["pct"].map("{:+.0%}".format)).to_string(index=False)
      if len(jumps) else "  none")

print("\n[8] Gaps - related tags the company DOES report, in its latest filing missing the metric:")
for tk, fsets in fact_store.items():
    for m in PUBLIC:
        have = set(fin[(fin["ticker"] == tk) & (fin["metric"] == m)]["accession_number"])
        missing = index[(index["ticker"] == tk) & ~index["accession_number"].isin(have)]
        if missing.empty or m not in DISCOVER:
            continue
        f = missing.sort_values("report_date").iloc[-1]
        end, hits = f.report_date.strftime("%Y-%m-%d"), set()
        for fs in fsets:
            for tag, node in fs["facts"].get("us-gaap", {}).items():
                if re.search(DISCOVER[m], tag):
                    for pts in node.get("units", {}).values():
                        hits |= {f"{tag}={p['val']:,.0f}" for p in pts
                                 if p.get("accn") == f.accession_number and p.get("end") == end}
        print(f"  {tk} {m} ({n_filings[tk] - len(missing)}/{n_filings[tk]}), FY{f.fiscal_year}: "
              + ("; ".join(sorted(hits)[:12]) or "no related tag in that filing"))

print("\nNulls:")
print(fin.isna().sum()[lambda s: s > 0].to_string())

"""## 7. Ground truth - is every number the number printed in its filing?

Ground truth for the EXTRACTION: each figure must equal what the filing it is
attributed to reports, for the right period. The evaluation benchmark's expected
answers are generated from this table, so it has to be right first.

  Level 1 (every row)       the figure exists in SEC's data under the stated tag, filing
                            and period - for both the as-reported and the headline value.
  Level 2 (sampled filings) the figure is in the filing's OWN XBRL instance (same tag, same
                            period, no dimensions), and appears in the visible 10-K text.
                            Sample = each company's earliest and latest filing plus its
                            riskiest (restated / not-reported / tag-switch) filings.
  Level 3 (manual)          hand-copied from the printed statements (ground_truth_manual.csv).
                            Levels 1-2 read the company's own tagging, so only this level can
                            catch a filing that tagged the wrong number.
"""

GT_EXTRA_FILINGS = 2      # riskiest filings per company, on top of earliest + latest
STD = lambda c: ~c.fillna("").str.startswith(("derived", "ext:"))   # standard-tag rows

# ---- Level 1 ---------------------------------------------------------------------
_points = {}
def raw_points(tk, tag, unit):
    """(accession, end, value) for every raw fact of a tag - no filtering at all."""
    key = (tk, tag, unit)
    if key not in _points:
        _points[key] = {(p["accn"], p["end"], float(p["val"]))
                        for fs in fact_store[tk]
                        for p in fs["facts"].get("us-gaap", {}).get(tag, {})
                                            .get("units", {}).get(unit, [])}
    return _points[key]

# Checked against value_latest - the figure as filed, before any split adjustment.
# Extension-tag and derived rows are not in companyfacts; level 2 / identities cover them.
l1_checked, l1_fail = 0, []
pub = facts_all[~facts_all["internal"]]
for r, as_std, lt_std in zip(pub.itertuples(), STD(pub["concept_as_reported"]),
                             STD(pub["concept_used"])):
    end = r.period_end.strftime("%Y-%m-%d")
    if pd.notna(r.value_as_reported) and as_std:
        l1_checked += 1
        if (r.accession_number, end, r.value_as_reported) not in raw_points(r.ticker, r.concept_as_reported, r.unit):
            l1_fail.append((r.ticker, r.metric, r.calendar_year, "as_reported"))
    if pd.notna(r.value_latest) and lt_std:
        l1_checked += 1
        if (r.source_accn, end, r.value_latest) not in raw_points(r.ticker, r.concept_used, r.unit):
            l1_fail.append((r.ticker, r.metric, r.calendar_year, "headline"))
print(f"Level 1: {l1_checked - len(l1_fail)}/{l1_checked} values found in SEC data "
      f"under their stated tag, filing and period")
if l1_fail:
    print(pd.DataFrame(l1_fail, columns=["ticker", "metric", "year", "which"]).to_string(index=False))

# ---- Level 2 ---------------------------------------------------------------------
FILING_HTML_DIR = os.path.join(DATA_DIR, "cache", "filings")   # written by path_a_sections


def strip_tags(html):
    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", t)))


def visible_text(url, accession=None):
    """The 10-K as a reader sees it: tags stripped, entities decoded.

    Path A already caches every filing's raw HTML under data/cache/filings, so this reads
    that instead of re-fetching 96 documents - which also lets the whole script re-run
    offline from the caches.
    """
    if accession:
        path = os.path.join(FILING_HTML_DIR, accession.replace("-", "") + ".html")
        if os.path.exists(path):
            with open(path, "rb") as f:
                return strip_tags(f.read().decode("utf-8", "replace"))
    r = http_get(url, timeout=120)
    if r is None:
        return None
    return strip_tags(r.text)


def display_forms(v, unit):
    """How a figure may be printed: in units, thousands or millions (EPS to the cent)."""
    v = abs(v)
    if unit == "USD/shares":
        return {f"{v:.2f}"}
    return {f"{v:,.0f}"} | {f"{v / s:,.0f}" for s in (1e3, 1e6) if v >= s}


risk = (fin.assign(r=fin["restated"] | fin["value_as_reported"].isna() | fin["tag_conflict"])
        .groupby("accession_number")["r"].sum())
if len(switches):
    for s in switches.itertuples():
        hit = index[(index["ticker"] == s.ticker) &
                    index["calendar_year"].isin([s.calendar_year - 1, s.calendar_year])]
        risk = risk.add(pd.Series(1, index=hit["accession_number"]), fill_value=0)
sample = []
for tk, g in index.sort_values("report_date").groupby("ticker"):
    picks = [g["accession_number"].iloc[0], g["accession_number"].iloc[-1]]
    ranked = risk.reindex(g["accession_number"]).fillna(0).sort_values(ascending=False)
    picks += [a for a in ranked.index if a not in picks and ranked[a] > 0][:GT_EXTRA_FILINGS]
    sample += picks
sample = index[index["accession_number"].isin(sample)]
print(f"\nLevel 2: checking {len(sample)} filings against their own XBRL instance and text...")

gt_rows = []
for f in sample.itertuples():
    xml = get_instance(f.cik, f.accession_number)
    inst = parse_instance(xml) if xml else None
    text = visible_text(f.doc_url)
    rows = fin[(fin["accession_number"] == f.accession_number) & fin["value_as_reported"].notna()
               & ~fin["concept_as_reported"].fillna("").str.startswith("derived")]
    for r in rows.itertuples():
        shown = [r.value_as_reported]           # figures that must appear in the text
        if inst is None:
            status = "no instance"
        elif r.concept_as_reported.startswith("ext:"):        # summed extension parts
            parts = r.concept_as_reported[4:].split("+")
            c = inst[(inst["ns"] == "ext") & inst["tag"].isin(parts) &
                     (inst["end"] == r.period_end.strftime("%Y-%m-%d"))]
            days = (pd.to_datetime(c["end"]) - pd.to_datetime(c["start"])).dt.days
            c = c[c["start"].isna() | days.between(ANNUAL_MIN_DAYS, ANNUAL_MAX_DAYS)]
            c = c.drop_duplicates("tag")
            status = ("match" if len(c) == len(parts) and np.isclose(c["val"].sum(), r.value_as_reported)
                      else "differs" if len(c) else "missing")
            shown = c["val"].tolist() or shown   # the sum is never printed; its parts are
        else:
            c = inst[(inst["ns"] == "us-gaap") & (inst["tag"] == r.concept_as_reported) &
                     (inst["end"] == r.period_end.strftime("%Y-%m-%d"))]
            status = ("match" if (c["val"] == r.value_as_reported).any()
                      else "differs" if len(c) else "missing")
        gt_rows.append(dict(
            ticker=r.ticker, fiscal_year=r.fiscal_year, calendar_year=r.calendar_year,
            metric=r.metric, accession_number=r.accession_number,
            concept=r.concept_as_reported, value_as_reported=r.value_as_reported,
            restated=r.restated, instance_check=status,
            visible_in_text=None if text is None
                            else all(any(s in text for s in display_forms(v, r.unit)) for v in shown),
        ))
gt = pd.DataFrame(gt_rows)
print(f"  instance check: {gt['instance_check'].value_counts().to_dict()}")
print(f"  visible in 10-K text: {gt['visible_in_text'].sum()}/{gt['visible_in_text'].notna().sum()}")
bad = gt[(gt["instance_check"] != "match") | (gt["visible_in_text"] == False)]
if len(bad):
    print(bad.assign(value=bad["value_as_reported"].map(M))
          [["ticker", "fiscal_year", "metric", "concept", "value", "instance_check",
            "visible_in_text"]].to_string(index=False))

# ---- Level 3 ---------------------------------------------------------------------
if os.path.exists(MANUAL_GT_CSV):
    man = pd.read_csv(MANUAL_GT_CSV).dropna(subset=["printed_value"])
    scale = {"units": 1, "thousands": 1e3, "millions": 1e6, "billions": 1e9}
    man = man.merge(fin[["ticker", "fiscal_year", "metric", "unit", "value_as_reported"]],
                    on=["ticker", "fiscal_year", "metric"], how="left")
    man["expected"] = man["printed_value"] * man["scale"].map(scale)
    man["ok"] = [same_figure(e, a, u) for e, a, u in
                 zip(man["expected"], man["value_as_reported"], man["unit"])]
    print(f"\nLevel 3: {man['ok'].sum()}/{len(man)} hand-checked values match")
    if (~man["ok"]).any():
        print(man[~man["ok"]][["ticker", "fiscal_year", "metric", "printed_value", "scale",
                               "value_as_reported"]].to_string(index=False))
else:
    print(f"\nLevel 3: {MANUAL_GT_CSV} not found - skipped")

"""## 8. Write"""

financials.to_csv(OUTPUT_CSV, index=False)
gt.to_csv(GT_REPORT_CSV, index=False)
print(f"\nWrote {len(financials):,} rows -> {OUTPUT_CSV}")
print(f"Wrote {len(gt):,} rows -> {GT_REPORT_CSV}")
