# Capstone Pipeline - Decisions, Logic Changes, Issues

Running log for `ingestion_pipeline.py` (filings index) and `path_b_financials.py`
(XBRL financials), plus model/cost strategy. Newest step at the bottom.
Numbering: I- issue, D- decision, C- cost, O- open item.

---

## Step 1 - 10-K filings index (2026-09-01)

**Goal:** one clean CSV = 10-K filing history, 10 companies, 10 years.
**Output:** `filings_10k_10yr.csv` - 96 rows, 12 columns, 0 nulls, 0 duplicate
`(ticker, fiscal_year)` pairs, 0 gaps in year coverage, all `doc_url`s return HTTP 200.

---

### Issues found and fixed

**I-1 - The 10-K filter was never running.**
*What:* `filings_10yr.csv` contained ~10,000 rows of every form type (Form 4, 144, 8-K...), not 10-Ks.
*Why:* the `is_10k` / `is_recent` masks were inside a `'''...'''` block, and the loop appended the raw `df`. It ran, so it looked fine.
*Fix:* filter uncommented and applied as its own step.
*Result:* 24,098 raw filings -> 96 10-K rows.

**I-2 - `pd.Timestamp.today()` silently dropped a fiscal year.**
*What:* MU came back with 9 years, not 10.
*Why:* `today()` carries the current **time of day**. Micron's FY2016 ended `2016-09-01 00:00:00`; the cutoff was `2016-09-01 19:44:13`. The comparison failed by hours. Worse, the row count would change depending on what time you ran the notebook - non-reproducible.
*Fix:*
```python
CUTOFF = (pd.Timestamp.today() - pd.DateOffset(years=YEARS_BACK)).normalize()
```
*Result:* MU 9 -> 10 years.

**I-3 - Broadcom's history lives under a different CIK.**
*What:* AVGO returned 8 years, starting FY2018.
*Why:* Broadcom redomiciled Singapore -> Delaware in 2018, creating a **new CIK**. EDGAR does not backfill old filings onto the new entity. FY2016 and FY2017 sit under Broadcom Pte. Ltd., CIK `0001649338`, which no longer appears in `company_tickers.json`.
*Fix:* explicit predecessor map, fetched as an extra target in the same loop:
```python
PREDECESSOR_CIKS = {"AVGO": ["0001649338"]}
```
*Result:* AVGO 8 -> 10 years. Both predecessor `doc_url`s verified 200.

**I-4 - `filings.recent` is a row cap, not a time window.**
*What:* only 2 of META's 14 10-Ks were being picked up.
*Why:* `recent` holds the last **~1000 filings of any form**. 919 of META's 1000 were Form 4 / 144 insider paperwork, so the window spanned only 2024-06 -> 2026-08. Older filings live in `filings.files` - pointers to separate JSON pages. Affected **8 of 10** companies (only AVGO and PLTR fit under the cap).
*Fix:* `get_company_filings()` fetches `recent` plus each archive page and concats. Archives with `filingTo < CUTOFF` are skipped - safe, because a filing can never report a period ending after it was filed.
*Result:* META 2 -> 10 in-window 10-Ks; raw pool 24,098 filings.

**I-5 - pandas `FutureWarning` on concat.**
*What:* `concatenation with empty or all-NA entries is deprecated`.
*Why:* some archive pages come back with columns entirely null.
*Fix:* `frames = [f for f in frames if not f.empty]` before `pd.concat`.

---

### Structural decisions

**D-1 - Ticker is the business key, not company name.**
Was `{title: cik}`. Company names are not stable: META's own filenames go `fb-12312021.htm` -> `meta-20221231.htm` mid-series. `get_cik_list()` now returns a DataFrame of `ticker / company / cik / cik_padded`.

**D-2 - Cutoff applies to `report_date`, not `filing_date`.**
"10 years of data" means 10 fiscal years covered. A FY2016 10-K is filed in early 2017; filtering on filing date shifts the whole window by one year.

**D-3 - `fiscal_year` derived from `report_date`.**
This is the **join key between the SQL and vector stores**. XBRL `companyfacts` is keyed by fiscal period, so deriving it here means the quantitative and qualitative paths can line up on the same filing later without a retrofit.

**D-4 - `doc_url` precomputed into the index.**
Path A needs it and the construction is non-obvious - Archives paths use the **unpadded** CIK and the accession number with dashes stripped:
```python
f"{ARCHIVES_BASE}/{int(cik)}/{accession_number.replace('-','')}/{primary_document}"
```

**D-5 - Strict `form == "10-K"`; `10-K/A` amendments excluded.**
Keeps one row per company-year. See O-5.

**D-6 - `cik` column holds the CIK that actually filed, plus a `predecessor_cik` flag.**
AVGO's FY2016/17 rows carry CIK `1649338`, not `1730168`. Both the doc URL and the future companyfacts call must use the filing entity's CIK, so storing the current one would break them.

**D-7 - Network failures degrade, not crash.**
`get_edgar_data()` retries 3x with exponential backoff and returns `None` instead of raising, so one bad company cannot kill a 20-request loop.

**D-8 - Dedupe on `accession_number`.**
`recent` and the archives can overlap at the boundary. Accession number is the true primary key.

---

### Open items

**O-1 - PLTR has 6 years, not 10.** Direct listing was Sept 2020; the FY2020 10-K is genuinely its first. Not fixable - the data does not exist. Affects any cross-company average before 2020.

**O-2 - `fiscal_year` is not economically aligned across companies.** Fiscal year ends vary a lot: NVDA Jan, MU Aug/Sep, ORCL May, AVGO Oct/Nov, others Dec. NVDA's "FY2025" (Feb 2024 - Jan 2025) is mostly *calendar 2024*. Comparing FY2025 across these companies compares different economic periods. Needs an explicit decision before any cross-company aggregation - likely a `calendar_year_aligned` column derived from where the majority of the fiscal period falls.

**O-3 - AVGO needs two `companyfacts` fetches** (both CIKs) when Path B is built.

**O-4 - The CSV is a stopgap.** This is really the `filings` table both stores point at; it should land in SQL alongside the XBRL facts rather than staying a file.

**O-5 - Restatements are invisible.** With `10-K/A` excluded, if a company amended a filing the index points at the original. Fine for now; worth revisiting if a ground-truth check ever disagrees with a known value.

**O-6 - `cik_padded` needs an explicit dtype on read.** The CSV stores `0000002488`
correctly, but `pd.read_csv` coerces it to `int64` and eats the leading zeros,
which would silently build `CIK2488.json` (404) in Path B. Always:
```python
pd.read_csv(OUTPUT_CSV, dtype={"cik_padded": str, "accession_number": str})
```
Section 7 of the notebook does this and asserts it.

---

## Step 2 - Model strategy, router contract, caching (2026-09-02)

Verification pass over `cost_analysis.docx` + `cost_model (1).xlsx`, plus three
decisions: Gemini-first, structured router output, and whether to add a KV cache.

---

### Cost analysis - what checks out

Every rate-card row I could verify against live published pricing is **correct**:
Gemini 3.5 Flash-Lite `$0.30/$2.50`, Gemini 3.7 Flash `$0.75/$3.75`, Gemini 3.1 Pro
`$2.00/$12.00`, GPT-5.6 Luna `$0.20/$1.20`, GPT-5.6 Terra `$2.00/$12.00`. The fork
structure (isolate one variable per tab, Estimator recombines) is sound, and the
headline conclusion - cost will not decide the model - holds.

### Cost analysis - issues found

**C-1 - Gemini 3.1 Pro has NO free tier.** Google's pricing page lists free-tier
access for the Flash line (3.8/3.7/3.6/3.5 Flash, 3.5/3.1 Flash-Lite, 2.5 family)
but **not** for 3.1 Pro Preview. The "free Gemini" plan is therefore a
**Flash-class-only** plan. Any Pro-tier work is paid from the first call.

**C-2 - Gemini 3.x prices double on 2027-01-01.** Listed prices run through
2026-12-31 only. Gemini 3.7 Flash goes `$0.75/$3.75` -> `$1.50/$7.50`. The docx
understates this as "one budget model's introductory price is scheduled to rise";
it is the whole 3.x line at 2x. Every Gemini row in Fork E doubles if the project
runs into 2027 on paid tier.

**C-3 - The Estimator's saved default is the worst case in the sheet.** GPT-5.6
Terra + GPT-4o router + chunk 1000 + top_k 10 = `$140.89`. Valid as a ceiling,
misleading as a plan. The realistic figure for this project is `$0` (free tier)
then low tens of dollars on paid Flash.

**C-4 - Router output of 10 tokens is under-modelled.** See D-10: the router should
return extracted parameters, not just a label, which is ~60-100 output tokens.
Still negligible in dollars, but the assumption row should say so.

**C-5 - Batch discount may not exist on free tier.** The model applies a 0.65
blended multiplier assuming 70% of eval volume runs batched at 50% off. Unverified
whether the Batch API is available to free-tier projects. Irrelevant while free
(everything is $0); matters when the paid estimate is refreshed.

---

### D-9 - Gemini free tier (Flash-class) for the whole verification phase

*Decision:* build and verify the pipeline on free Gemini Flash / Flash-Lite, then
switch to paid models for the accuracy and verification work.

*Why it is safe here:* free-tier usage is used by Google to improve their products.
Our corpus is **SEC EDGAR - public filings**, so there is no confidentiality issue.
This would be a blocker on private data; it is not one for this project.

**The important consequence: on free tier the binding constraint stops being dollars
and becomes requests per day.** The cost model measures the wrong thing for this
phase. At ~3.5 calls per question:

| Scenario | Effective questions | Calls | @250 RPD | @1000 RPD |
|---|---|---|---|---|
| Lean     | 1,950  | 6,825  | 27 days  | 7 days  |
| Moderate | 4,875  | 17,062 | 68 days  | 17 days |
| Heavy    | 10,400 | 36,400 | 146 days | 36 days |

So free tier comfortably covers pipeline verification and Lean evaluation, and
**cannot** carry a Moderate or Heavy eval programme on any sane schedule. That is
the trigger to switch to paid - throughput, not budget.

*Caveat:* Google no longer publishes fixed free-tier RPM/RPD tables. Limits are
per-project and shown in the AI Studio rate-limit dashboard; quotas were cut 50-80%
in Dec 2025. The 250 / 1000 RPD columns above are planning brackets, not quoted
figures. **Read the actual limits off the AI Studio dashboard before scheduling
eval runs.**

---

### D-10 - The router returns structured JSON, and does extraction as well as classification

*Decision:* the router call uses Gemini's schema-enforced structured output, and it
returns the **query parameters**, not just a route label.

*Why:* the quantitative path needs concrete arguments to build a SQL query -
which companies, which years, which metric. If the router only returns
`"quantitative"`, a second call is needed to extract those. Folding extraction into
the router makes it one call instead of two and gives the SQL layer a typed object
instead of prose to parse.

```python
from pydantic import BaseModel, Field
from typing import Literal

class RouterOutput(BaseModel):
    route: Literal["quantitative", "qualitative", "both"]
    tickers: list[str]      = Field(description="ticker symbols, [] = all in scope")
    start_year: int | None                    # calendar_year, per D-2/O-2 mapping
    end_year: int | None
    metric: str | None      = Field(description="e.g. revenue, operating_margin")
    section: Literal["risk_factors", "mda", "any"] = "any"
    reasoning: str          = Field(description="one sentence, for eval debugging")

response_format={"type": "text", "mime_type": "application/json",
                 "schema": RouterOutput.model_json_schema()}
```

Two notes: only a subset of JSON Schema is supported (basic types; deeply nested
schemas get rejected), and schema enforcement guarantees *syntactic* validity only -
`route` will always be one of the three literals, but whether it is the **right**
one is exactly what the router-accuracy evaluation has to measure. `reasoning`
exists to make those failures diagnosable.

The year fields resolve to `calendar_year`, not `fiscal_year` - see O-2, still open.

---

### D-11 - Do NOT implement a KV / context cache

*Investigated and rejected for now.* Gemini context caching has a **minimum of 4,096
input tokens** (3.x Flash and 3.1 Pro; 2,048 on 2.5). Our per-call inputs from the
Assumptions tab:

| Call | Input tokens | Above 4,096 threshold? |
|---|---|---|
| Router     | 300   | no |
| Synthesis  | 1,675 | no |
| Quant      | 2,175 | no |
| Qualitative| 3,175 | no |

**Every call is below the threshold, so caching would never activate at baseline
settings.** Worse, only a stable *prefix* is cacheable, and ours is the ~600-token
system prompt - permanently under the minimum on its own. The retrieved chunks
differ every request by construction. The docx reached this conclusion qualitatively;
the 4,096 number makes it concrete.

Raising retrieval to chunk 800 x top_k 5 (4,675 tokens) does cross the threshold, but
the shared prefix is still only ~600 tokens, so the saving is ~600 tokens at 90% off -
a fraction of a cent. Not worth the complexity.

*The one case that would change this:* a **single-filing deep-dive mode**, where a
user asks several questions about one company-year. There the whole ~40k-token
narrative could go into an explicit cache and be answered against directly, skipping
retrieval - cache-augmented generation rather than RAG. Cached input bills at 10% of
standard, storage ~$1.00 per 1M tokens per hour (~$0.04/hour for one filing). Worth
revisiting only if that mode is actually built.

*Implementation coupling if it is ever revisited:* the Interactions API supports
**implicit caching only**. Explicit cache objects require the generateContent API,
so the SDK surface choice and the caching strategy are not independent.

---

## Step 3 - Fiscal calendar + pinned window (2026-09-07)

Closes **O-2**. Output: `filings_10k_10yr.csv` - **96 rows, 13 columns**, every
company covering calendar 2016-2025 (PLTR 2020-2025), no gaps, no duplicates.

### D-12 - Hardcode the fiscal-year OFFSET, not the fiscal-year-end month

*What:* `FISCAL_CALENDAR` maps each ticker to `{fy_end, offset}`, and
`calendar_year = fiscal_year + offset`.

*Why the offset and not the month:* the month is **not a stable fact**. AMD, AVGO, MU
and NVDA are 52/53-week filers whose period end drifts - Broadcom lands anywhere in
`10-29..11-04` and Micron in `08-28..09-03`, so both straddle a month boundary. Their
FY-end *month* changes between years; their offset does not.

| Offset | Tickers | Meaning |
|---|---|---|
| `0`  | AMD, AMZN, AVGO, GOOGL, META, MU, PLTR | FY label == calendar year it covers |
| `-1` | NVDA, MSFT, ORCL | FY label is one year ahead of the period it covers |

MSFT splits exactly 6/6 months across two calendar years; resolved by the standard
convention that a fiscal year ending on or before Jun 30 belongs to the prior year.

*Both columns are kept, deliberately:*
- `fiscal_year` - the company's own label, the one printed in the filing. The vector
  store and every quoted passage use this, or citations contradict their own source.
- `calendar_year` - the comparison axis. SQL aggregates on this so "2024" means the
  same economic period for all ten companies.

The pair is also the **router's translation layer** (D-10): `start_year`/`end_year`
arrive as calendar years and resolve to a different `fiscal_year` per company.
Verified: `calendar_year == 2024` returns MSFT FY2025, NVDA FY2025, ORCL FY2025
alongside the December filers' FY2024.

*Not trusted blindly:* the hardcoded offset is asserted against an independently
derived value - the midpoint of the 12-month period, `(report_date - 6 months).year` -
on all 96 rows. A company changing its fiscal calendar in a future year now fails
loudly instead of silently corrupting every aggregate.

### I-6 - The rolling cutoff made the corpus non-reproducible

*What:* re-running the unchanged pipeline six days later produced **95 rows, not 96**.
*Why:* `CUTOFF = today() - 10 years` is a moving target. On 2026-09-07 the floor became
2016-09-07, and Micron's FY2016 (ended 2016-09-01) aged out. Nothing errored.
*Why it matters:* an evaluation set keyed to specific filings would silently drift out
of alignment with its own ground truth between runs.
*Fix (D-13):* the window is now **pinned** as `START_YEAR = 2016`, `END_YEAR = 2025`,
filtered on `calendar_year`. `CUTOFF` survives only as an archive-pruning floor, set
one year loose because an offset -1 company's calendar-2016 period ends in mid-2017.
Widening the study is now a deliberate edit to two constants.

### O-2 - CLOSED. New open item:

**O-7 - `END_YEAR = 2025` is a manual bump.** FY2026 data exists for MSFT, NVDA and
ORCL already and will land for the December filers in early 2027. Extending the study
means editing the constant, not waiting for it to happen automatically - which is the
intended trade for reproducibility.

---

## Step 4 - Path B: XBRL companyfacts -> financial facts (2026-09-07)

New file `path_b_financials.py`. Output `financials_long.csv` - **860 rows**, long
format, one row per company x period x metric, joined to the filings index.

**Ground truth: 89/89 values (100%) located verbatim in their own 10-K**, checked
across all ten companies by fetching each filing's HTML and searching for the
extracted figure in millions / thousands / billions. This is proposal evaluation
criterion #2 ("quantitative answers match known-correct values") passing on the
extraction layer.

### I-7 - `fy` and `fp` describe the FILING, not the period

*What:* the obvious filter - `fy == 2025 and fp == "FY"` - is wrong.
*Why:* a datapoint carrying `fy=2010, fp=FY` had `start=2007-01-29, end=2008-01-27`.
It is FY2008 data appearing as a comparative inside the FY2010 10-K. NVDA's period
ending 2025-01-26 appears with `fy=2025` AND `fy=2026`, same value, three accessions.
*Fix:* identify the period by `end`; use `(end - start).days` between 350 and 380 to
isolate annual figures from the 90 / 181 / 272-day cumulative rows. `form == "10-K"`
selects the filing type; `fy`/`fp` are not used at all.

### I-8 - Later filings are sometimes LESS precise, so keep the earliest

*What:* the same period reported by different filings can disagree.
*Why:* not restatement - **precision**. NVDA reported net income as `439,990,000` in
2014 and `440,000,000` in 2016, having moved from thousands to millions. Assets went
`7,201,368,000` -> `7,201,000,000`. The newer filing is the rounder one.
*Fix:* `sort_values("filed").drop_duplicates(subset="end", keep="first")`. Earliest is
also the filing whose narrative Path A indexes, so number and commentary come from one
document - which is what makes the hybrid answer coherent.

### I-9 - Revenue tags: components masquerading as totals, and two accounting bases

Two distinct traps, both real in this corpus:

**(a) Component tags.** For AMZN, `SalesRevenueGoodsNet + SalesRevenueServicesNet ==
SalesRevenueNet` exactly, every year. A naive priority list containing a component tag
would silently return a fraction of revenue. Only totals are in `CONCEPTS["revenue"]`.

**(b) Genuine disagreement between total tags.** MSFT FY2016 revenue is `91,154M` under
`RevenueFromContractWithCustomerExcludingAssessedTax` and `85,320M` under
`SalesRevenueNet`. Both are correct: the first is ASC 606 restated, the second is the
original ASC 605 figure. Same for AMD and ORCL - 5 rows across 3 companies.

*Decision:* prefer the ASC 606 tag, so the series is internally consistent for trend
analysis, and record `concept_used`, `tag_conflict` and `alt_values` on every row so
the choice is auditable. **Consequence to watch:** for those 5 rows the SQL number will
NOT match the figure printed in that year's 10-K, which is the document Path A quotes.
A hybrid answer spanning the ASC 606 boundary can therefore show a number and a quote
that disagree - exactly the class of error the proposal's verification agent is meant
to catch. Flagged, not hidden.

### D-14 - Join on (ticker, period_end == report_date)

The XBRL period end equals the `report_date` the submissions API reports for that
filing, so an inner join carries `fiscal_year`, `calendar_year` and
`accession_number` onto every number. This is the concrete realisation of D-3: the
quantitative row and the narrative chunk now share a filing identity. It also scopes
output to the pinned window for free.

### O-8 - SEC's own `frame` disagrees with our MSFT offset - CLOSED, recommendation WITHDRAWN (Step 5, D-16)

*Correction:* the 6/6 "tie" below counted months. Counting days, a Jul 1-Jun 30 year has
184 days in its start year and 181 in its end year, so MSFT's `-1` offset was right. The
recommendation to switch to `offset: 0` is withdrawn; SEC's frame is a convention difference.

Where SEC publishes a clean `CY####` frame, it agrees with our `calendar_year` on
**90.6%** of rows. Every disagreement is MSFT, and it is the 6/6 tie from D-12:
MSFT's fiscal year ending 2026-06-30 is `CY2026` to SEC, `calendar 2025` to us.
NVDA (Jan end) and ORCL (May end) agree with SEC everywhere.

So SEC's rule for a June-30 year end is "the calendar year it ends in", the opposite
of the convention adopted in D-12. Economically the tie is arbitrary - the overlap
with a December filer's year is 6 months either way - but agreeing with the
authoritative source is externally checkable and a verification agent would flag the
mismatch otherwise. **Recommend switching MSFT to `offset: 0`**, which moves MSFT's
corpus from fiscal 2017-2026 to fiscal 2016-2025 and requires re-running both scripts.
Not applied yet.

### O-9 - Metric coverage gaps are real, and fixable by extending the tag lists

| Company | Missing | Reason |
|---|---|---|
| AMZN | gross_profit, rnd_expense | Amazon presents neither line; R&D is inside "Technology and infrastructure" |
| GOOGL, META | gross_profit | not presented as a line item |
| AMD, AMZN, ORCL | liabilities | only `LiabilitiesAndStockholdersEquity` is tagged |
| ORCL | cost_of_revenue | split into cloud / hardware / services components |
| AVGO | net_income 6/10, stockholders_equity 4/10 | predecessor entity uses `ProfitLoss` and the "IncludingPortionAttributableToNoncontrollingInterest" variants |

None of these are extraction bugs - the mechanism for fixing them is the priority list
that already exists, plus two derived metrics (`gross_profit = revenue -
cost_of_revenue`, `liabilities = LiabilitiesAndStockholdersEquity - equity`).

*O-9 closed in Step 5* - every gap above is filled except AMZN rnd_expense (not reported).

---

## Step 5 - Path B finished: provenance, restatements, splits, dynamic periods (2026-09-21)

Output: `financials_long.csv` - **1,680 rows, 18 metrics** (1,728 possible), 24 columns.
`filings_10k_10yr.csv` unchanged (byte-identical, 96 rows). Local env: Python 3.12 + git
installed; repo initialised with a baseline commit of the Step 1-4 state.

Checks, all passing: calendar year from XBRL dates = index on 96/96 filings; fiscal-year
label = XBRL `fy` on 96/96; balance-sheet and gross-profit identities hold on both value
columns; ground truth L1 3,067/3,067, L2 621/621 (39 filings), L3 10/10 (see D-20).

### I-10 - 29 rows were attributed to the wrong filing (the provenance bug)

*What:* 29/860 values were first filed AFTER the period's own 10-K (a later filing's
comparative), yet `accession_number` pointed at the original. E.g. AMD cost_of_revenue
2016: `filed 2019-02-08` on the FY2016 accession.
*Why:* dedupe ran per TAG. AMD's FY2016 10-K used `CostOfGoodsSold`; the tag list only had
the newer `CostOfGoodsAndServicesSold`, which first appears in 2019 - so the "earliest"
value of that tag was a 2019 comparative. The period join then labelled it with the 2016 filing.
This also falsified I-8's claim that "earliest = the document Path A indexes".
*Fix:* resolution is now driven by the index, per filing: a filing's as-reported value can
only come from facts whose `accn` IS that filing, under the highest-priority tag it used.
Old tag names added (`CostOfGoodsSold`, `...ContinuingOperations`).
*Result:* 11 rows remain where the own filing genuinely lacks the metric (incl. ORCL
FY2017-18 cost of revenue and the gross profit derived from it); they carry
`value_as_reported = NaN` instead of a mislabelled number.

### I-11 - Tag switches: 34 in the as-reported series, 5 of them real basis changes

*What:* series change tags mid-decade (NVDA revenue RFCWC -> Revenues 2022, GOOGL
flip-flops four times, etc.).
*Fix:* per-filing resolution (I-10) makes a switch harmless to extraction; check [4]
classifies each: if the prior year's figure is unchanged in later filings -> `relabel`
(29), else `BASIS CHANGE` (5: AMD revenue and cost 2018, MSFT revenue 2017, ORCL revenue
2018 - all ASC 606 - and GOOGL long-term debt 2024, which moved between tags that do and
don't include finance leases).

### I-12 - ORCL's `GrossProfit` tag is not gross profit

*What:* FY2017-18 `GrossProfit` = 23,017M / 24,287M; revenue - cost of revenue = 30,340M /
31,323M. Oracle presents no gross-profit line; the tag comes from a note.
*Why it slipped through:* the identity check ran on as-reported values only, and ORCL's own
FY2017-18 filings lack cost of revenue.
*Fix:* identity checks now also run on headline values; `EXCLUDE_TAGS` drops the tag for
ORCL, with the failed identity as the documented justification (the only allowed reason).

### I-13 - Stock splits mixed share bases inside `value`

*What:* a later 10-K restates EPS / share counts for a split, but only for the 2-3 years it
presents. NVDA 2019 diluted shares jumped +296%, AMZN 2020 +1,923%.
*Fix:* D-18. *Result:* 36 values converted; no split-sized jumps remain.

### I-14 - Local SSL failure (environment, not code)

`CERTIFICATE_VERIFY_FAILED` on every SEC request: Norton inspects HTTPS with its own root
certificate, which Windows trusts but Python's bundle doesn't. Fixed with
`pip install pip-system-certs` (Python uses the Windows store). Verification stays ON. Colab unaffected.

### D-15 - 10-K/A considered and excluded (D-5 stands)

Only **2** 10-K/As fall in the window (AMD FY2025, GOOGL FY2018), and most 10-K/As are
Part III-only (no financials). Restated figures still enter via later 10-Ks' comparatives
(D-17). Revisit only if a ground-truth check disagrees with a known value (O-5).

### D-16 - Calendar year from period dates; the offset table is now only a check

*Logic:* `calendar_year` = the calendar year holding the **majority of the period's days**
(ties -> start year). Index: period = 12 months ending `reportDate`. Path B: the filing's
real XBRL `start`/`end`; instants inherit their filing's period (so MSFT's June balance
sheet and its income statement land in the same year).
`fiscal_year` = year the period ends, except a year ending in the first week of January
takes the prior year (52/53-week convention) - verified against XBRL `fy`.
`FISCAL_CALENDAR` -> `EXPECTED_OFFSETS`: optional assertion; a new ticker needs no entry.
*Result:* identical to the old offsets on all 96 filings. SEC frame agreement 90.1%;
all 108 disagreements are MSFT (SEC assigns June year-ends to the end year).

### D-17 - Two values per figure: `value` (latest) and `value_as_reported`

- `value_as_reported` - the period's own 10-K. Use where the number must match quoted text
  (the narrative-vs-numbers cross-check).
- `value` - the **preferred tag first, then the most recent filing** reporting that period
  (so a fallback like `ProfitLoss` never beats `NetIncomeLoss` for being newer); an older,
  more precise report of the same figure wins over a rounded one (I-8). Use for trends.
- `restated` flags a difference beyond rounding (84 rows). `same_figure()` treats
  439,990,000 vs 440,000,000 as one figure (rounding capped at millions).
- `AS_OF_DATE = 2026-09-21` pins "latest" (same lesson as I-6) - bump deliberately.
- New columns: `period_start`, `unit`, `concept_as_reported`, `source_accn`,
  `source_filed`, `derived`, `split_factor`, `note`.

### D-18 - Stock splits detected from the data, never configured

Two filings reporting the same period with diluted shares (or inverted EPS) in a clean
integer ratio -> a split between them. Ratios >= 1000 are units errors (NVDA 2011), not
splits. Found: AMZN 20:1, GOOGL 20:1 (2022), NVDA 4:1 (2021) and 10:1 (2024), AVGO 10:1
(2024). Only `value` is adjusted; `value_as_reported` stays as printed.

### D-19 - Metric set: 10 -> 18, and three ways to fill a metric

Added: sga, eps_diluted, diluted_shares, capex, sbc, cash, inventory, long_term_debt.
Margins, growth and free cash flow are SQL views, not stored rows.
1. **Standard tags**, priority-ordered totals.
2. **`derive` formulas** only where no tag covers the filing (`derived=True`):
   gross_profit, sga (S&M + G&A), liabilities (L&SE - total equity - temporary equity).
3. **`EXTENSION_TAGS`** - company-specific tags read from the filing's own XBRL instance
   (companyfacts omits them): ORCL cost_of_revenue = cloud/license-support + hardware +
   services expenses (the user's choice: sum the parts; every part must exist, never a
   partial sum); NVDA capex FY2017-23 (`nvda:PurchasesOfPropertyAndEquipmentAndIntangibleAssets`).
Onboarding a company: run, read check [8] (related tags it does report) and the identity
checks, then extend lists - never guess.

### D-20 - Ground truth, three levels (for extraction correctness)

| Level | Scope | Test | Result |
|---|---|---|---|
| 1 | every row | value exists in SEC data under the stated tag, filing, period (both columns) | 3,067/3,067 |
| 2 | 39 filings: each company's earliest, latest + 2 riskiest | same tag + period, no dimensions, in the filing's OWN XBRL instance; figure appears in the visible 10-K text | 621/621, 621/621 |
| 3 | `ground_truth_manual.csv` | hand-copied from printed statements | 10/10 (NVDA FY2025 only) |

Levels 1-2 read the company's own tagging, so only level 3 can catch a mis-tagged filing.
Report written to `ground_truth_report.csv`.

### Open items

**O-10 - "Latest" only reaches 2-3 years forward.** A later 10-K restates only the years it
presents. Companies adopting ASC 606 on a modified-retrospective basis never restated
2016-17, so those years stay on ASC 605 in `value`. Check [4] flags the breaks it can see;
growth across 2017->2018 should be caveated for AMD, MSFT, ORCL, AVGO.

**O-11 - Level 3 needs ~15 more hand checks**, weighted to risky rows: ASC 606 years (AMD /
MSFT / ORCL 2016-17), the 11 no-own-filing rows, AVGO predecessor years, ORCL summed cost,
split-adjusted EPS.

**O-12 - Remaining gaps are genuine absences**, not extraction failures: AMZN rnd_expense
(not reported); GOOGL diluted_shares pre-2022 (per share class); inventory for META, PLTR,
some GOOGL/ORCL years (no line); long_term_debt for META pre-2021, PLTR, NVDA FY2017-19
(tagged only as `LongTermDebt`, which includes the current portion - left out deliberately).

**O-13 - `long_term_debt` mixes definitions** (with / without finance leases) - visible in
`concept_used`; treat cross-company debt comparisons with care.

---

## Step 6 - SQLite load (2026-09-21)

New file `load_sql.py` -> `capstone.db`. Closes **O-4** (the CSV stopgap).

### D-21 - A separate loader; the database is a build output

*Why a third script, not part of Path B:* extraction (SEC -> CSV) and storage (CSV -> SQL)
change for different reasons; the `filings` table comes from script 1, not Path B; and the
DB can be rebuilt in seconds without touching SEC. The CSVs stay the diffable source of
truth; `capstone.db` is dropped and rebuilt every run and git-ignored.
*Why SQLite:* built into Python, one file, no server or account; window functions for
growth. Postgres (Supabase / Neon) only if a multi-user app is deployed - SQL ports over.
Viewer: DB Browser for SQLite.

### D-22 - Schema: 4 tables, 3 views, parameterised templates

| Object | One row = | Key |
|---|---|---|
| `companies` | company | `ticker`; peer group, current CIK, FY-end |
| `filings` | 10-K | `accession_number`; UNIQUE (ticker, calendar_year) |
| `metrics` | router vocabulary | `metric`; 18 stored (`fact`) + 6 computed (`view`) |
| `financial_facts` | company x filing x metric | PK (ticker, metric, accession_number); UNIQUE (ticker, metric, calendar_year) |
| `v_financials_wide` | company-year | one column per metric |
| `v_ratios` | company-year | gross / operating / net margin, R&D intensity, FCF, FCF margin |
| ~~`v_growth`~~ | - | **deleted 2026-11-11 (D-53)**: year-on-year only, nothing read it, and `change_pct` held a fraction. Its `same_concept` check is now a flag in `quant()` |

Views use the headline `value`. Division uses `NULLIF(..., 0)`: a missing input gives NULL,
never a fake 0. Foreign keys enforced (`PRAGMA foreign_keys = ON`).
Query templates (`metric_series`, `growth_series`, `ratio_series`) take the router's JSON
fields as bound parameters; ratio names are whitelisted. The LLM picks WHAT to ask; SQL does
the arithmetic.

*Result:* 10 companies, 96 filings, 24 metrics, 1,680 facts. Row counts match the CSVs, no
foreign-key violations, no duplicates, 10/10 hand-checked anchors intact, NVDA FY2025 gross
margin 75.0% (= 97,858 / 130,497).

### I-15 - KEY POINT: never build a database file directly on Google Drive

*What:* the Colab run reported success, but `capstone.db` downloaded from Drive was **8 KB
and completely empty** - no tables, no views, no rows. Nothing in the log looked wrong.
*Why:* Drive in Colab is a network (FUSE) mount with no real file locking, which SQLite
requires. Writes are buffered and never flush, so the file exists but its contents never
reach Drive. Plain sequential writes (the CSVs) are unaffected - this only bites
database files.
*Fix:* build on the runtime's own disk, close the connection, then copy the finished file:
```python
DB_BUILD = "/content/capstone.db" if IN_COLAB else DB_PATH   # build local
conn.close()                                                  # flush everything
shutil.copy(DB_BUILD, DB_PATH)                                # then copy to Drive
```
The run now prints the built file's size, so an empty build is visible immediately.
*Applies again to Path A:* **Chroma is also a local database file** - build it under
`/content`, then copy the folder to Drive. Same for any SQLite/DuckDB/LMDB store added later.

---

## Step 7 - Path A: 10-K sections extracted (2026-09-29)

New file `path_a_sections.py`. Output: `sections/<accession>_<section>.txt` (16 MB) +
`sections_index.csv` - **192 rows = 96 filings x 2 sections**, no failures.
Raw HTML cached under `cache/filings/` (320 MB, git-ignored, re-fetchable).

Median section size per company (chars) - PLTR's risk factors really are ~290k, AMZN's
really are short; the spread is the companies, not the parser:

| | AMD | AMZN | AVGO | GOOGL | META | MSFT | MU | NVDA | ORCL | PLTR |
|---|---|---|---|---|---|---|---|---|---|---|
| MD&A | 37k | 50k | 69k | 60k | 67k | 56k | 43k | 41k | 89k | 58k |
| Risk factors | 111k | 51k | 107k | 74k | 166k | 69k | 80k | 70k | 76k | 289k |

### D-23 - A section is "heading to next heading", and a heading OWNS its line

*Logic:* find every candidate heading, take the span to the next end-heading after it, and
accept the FIRST span that reaches `MIN_CHARS` (5,000). A heading qualifies only if
nothing precedes it on its line and at most ~120 characters follow it - that one rule is
what separates real headings from prose.
*Why not longest-span:* tried first, and it was wrong on 3 of the 5 test filings (I-16).
*Why not a library:* the three failures below were each ~20 minutes to diagnose with the
five-filing sample, so `edgartools` was never needed. Reconsider if a new company fails.
*Boundaries:* Item 1A -> Item 1B / **Item 1C Cybersecurity** (mandatory from Dec 2023) /
Item 2; Item 7 -> Item 7A / Item 8.

### I-16 - Cross-references matched as headings

*What:* AMD, NVDA and ORCL extracts began mid-sentence, inside the forward-looking
statements paragraph ("...described in Part I, Item 1A Risk Factors in this Annual
Report..."), and then ran to the signature page because no end heading followed.
*Fix:* the own-the-line rule above. A cross-reference always sits inside a sentence.

### I-17 - MSFT and ORCL do not print the item label with the heading

*What:* 12 filings extracted 26 characters - the table-of-contents row.
*Why:* their heading is a bare "Risk Factors" line; "Item 1A" sits in its own table cell.
*Fix:* each section carries a LIST of start patterns - with the item label and without it.

### I-18 - Headings are split mid-word by styling

*What:* MSFT still failed after I-17. Its heading strips to `ITEM 1A. RIS K FACTORS` -
part of the word is wrapped in its own styled element. Same artifact as `ITEM 1. B USINESS`
and the `T able of Contents` seen in every filing.
*Fix:* `phrase()` builds patterns letter-by-letter allowing one optional SPACE between
letters (never a newline, which would let two headings run together):
```python
def phrase(words):
    return r"\s+".join(r"[ ]?".join(word) for word in words.split())
```

### D-24 - Validation checks the BOUNDARIES, not the length

Length alone hid every bug above (a wrong section is still huge). Each section is checked:
starts with its own heading; contains no later heading of its own end markers (using the
same own-the-line rule, so cross-references don't false-positive); contains no signature
block or auditor's report. **192/192 pass.** Filings are also decoded as UTF-8 with a
CP1252 fallback - pre-2019 filings are CP1252 and declare no charset.

### O-14 - Only boundaries are verified, not completeness

Nothing checks that the middle of a section is intact (e.g. a table dropped mid-way).
Spot-read a few before embedding. No filing in this corpus incorporates MD&A by reference
to an exhibit, which would produce a valid but near-empty section - the MIN_CHARS flag
would catch it.

---

## Step 8 - Path A: chunks (2026-09-29)

New file `path_a_chunks.py`. Output `chunks.csv` (20 MB, git-ignored) +
`chunks_summary.csv` - **6,986 chunks** from 192 sections, ~2.6M words
(~3.4M tokens to embed). Median 388 words; 36 / 64 / 168 chunks per filing (min/median/max).

### D-25 - Chunk sizes are set in WORDS, not tokens

Gemini's tokenizer is not available offline and every model counts differently. English
prose runs ~1.3 tokens/word, so `TARGET_WORDS = 380` is the ~500-token chunk the cost
model assumes and keeps top_k=5 inside the answer budget. `MAX_WORDS = 450` is a ceiling
checked before a line is added; 46 chunks (0.7%) still exceed it because one sentence-split
piece can land above it on its own - largest 535 words, which is harmless.
`OVERLAP_WORDS = 60` carries the tail of each chunk into the next, trimmed forward to the
next sentence start so a chunk never opens mid-sentence.

### D-26 - Every chunk is prefixed with its identity, and the prefix is embedded

```
NVDA fiscal 2025 10-K | Risk Factors (Item 1A) | <subheading>

<body>
```
Without it, boilerplate risk language retrieves identically for all ten companies. The
prefix is what lets "NVIDIA 2023 supply-chain risk" match the right company-year.
Metadata columns are the SAME keys SQL uses - ticker, fiscal_year, calendar_year,
accession_number - plus `chunk_id` (`<accession><section><index>`), the citation key the
verifier will quote (D-20, and the professor's evidence/verifier idea).

### I-19 - Chunking on blank lines lost every subheading

*What:* first run - 0% of chunks had a subheading, mean size 595 words, max 1,396.
*Why:* (a) a heading and its first paragraph are often separated by a SINGLE newline, so
blank-line blocks buried the heading inside the body; (b) size was only checked AFTER
adding a piece, so a chunk could overshoot by a whole paragraph plus the overlap.
*Fix:* lines are the unit, not blocks; the size check runs BEFORE a piece is added.
*Result:* 100% of chunks carry a subheading, median 388 words.

### D-32 - `sections_index.csv` carries every filing field; the chunker reads two inputs, not three

*What:* the sections index already copied five filing columns forward (ticker, fiscal_year,
calendar_year, accession_number, doc_url), yet the chunker still opened
`filings_10k_10yr.csv` to look up `company` and `report_date` - and re-read `doc_url` it
already had. Copying bought no simplification while the join remained.
*Fix:* `company` and `report_date` are added to the sections index (now 14 columns), and
the chunker drops `INDEX_CSV`, the `meta` lookup, the per-row `meta.loc[...]`, and the
"chunks point at filings not in the index" assertion - that check is now structural,
since a chunk cannot exist without the section row it came from.
*Result:* identical output - 192 sections, 6,986 chunks, `company` / `report_date` /
`doc_url` populated on all 6,986 rows.

### D-27 - Page furniture removed in two passes

Fixed patterns (bare page numbers, "Table of Contents", "PART II", "Item 7."), then any
short line repeated 4+ times in the section - the generic pass that removes a
company-specific running header without naming the company. 0 chunks still contain
"Table of Contents" (the styling-split form from I-18 included).

---

## Step 9 - Path A: embeddings + Chroma (2026-10-05, code ready, run pending a key)

New file `path_a_embed.py`: `chunks.csv` -> Gemini embeddings -> persistent Chroma
collection `filings_10k`. 6,986 chunks, ~3.4M tokens, 140 batches of 50.

### D-28 - The collection is its own checkpoint

Chunks already in Chroma are skipped on start, so a free-tier daily cap means "run it
again tomorrow", never "start over". No separate checkpoint file to keep in sync.
Retries use exponential backoff and treat 429 as retryable (usually "too fast this
minute"); if it is the daily cap the run stops with everything so far already stored.

### D-29 - Documents and queries use DIFFERENT task types

`RETRIEVAL_DOCUMENT` when storing, `RETRIEVAL_QUERY` when searching. Using one for both
quietly degrades every search, with nothing in the output to show it. `DIMENSIONS = 1536`
(the model's native 3072 halves to this at ~no quality cost); below 3072 Gemini does NOT
return unit vectors, so the script normalises them - cosine distance assumes unit length.

### D-30 - Metadata filters, not hope

Chunk metadata uses the same keys as SQL (ticker, fiscal_year, calendar_year, section,
accession_number), so "NVDA 2024 MD&A" is a hard pre-filter in Chroma rather than
something the embedding is trusted to have noticed. This is also how the router's parsed
parameters (D-10) reach the qualitative path.

### I-21 - Gemini auth keys cannot reach the Generative Language API (blocked, worked around)

> **SUPERSEDED on 2026-10-25 - see I-24.** An AQ key from a new AI Studio project
> authenticates on both surfaces. The conclusion below ("this endpoint rejects that
> credential type outright") is false. The observation was real; the cause was not.

*What:* every call returned `401 UNAUTHENTICATED` / `ACCESS_TOKEN_TYPE_UNSUPPORTED`, on
`v1` and `v1beta`, by query parameter and by header, with a freshly created key.
*Why:* since **28 May 2026** every new AI Studio key is an **auth key** - format
`AQ.Ab8...`, 53 chars, bound to a service account - not the old `AIza...` standard key.
This endpoint rejects that credential type outright. Not a quota, SDK or code problem;
the free tier was never reached.
*Time cost:* most of a session. The fix was to stop debugging Google auth and switch
backends. Revisit only if the key situation changes (a standard key, or Vertex AI with a
service-account JSON and billing enabled).

### D-33 - `EMBED_BACKEND`: local embeddings by default, Gemini optional

`"local"` runs `BAAI/bge-large-en-v1.5` through sentence-transformers: 1024 dimensions,
no key, no quota, free. (The first build used `bge-small`, 384 dims, while the API was
still being diagnosed; re-embedded with `bge-large` on 2026-10-12 - MTEB retrieval 54.29
vs 51.68.) The model name is part of the collection name, so a model change creates a new
collection instead of silently polluting the old one. `"gemini"` keeps the API path for later comparison. The two are
NOT interchangeable - vectors from different models cannot be compared - so each backend
gets **its own collection** (`filings_10k_local` / `filings_10k_gemini`) and switching
means re-embedding everything. Pick one before the evaluation runs and keep it.
bge wants its instruction on the QUERY only, documents bare - the same asymmetry Gemini
gets from RETRIEVAL_QUERY / RETRIEVAL_DOCUMENT (D-29).

### Step 9 result (2026-10-07)

**6,986 / 6,986 chunks embedded**, store 149 MB at `data/chroma/`. ~19s per 256 chunks on
CPU (~9 min); a Colab T4 does it in about two minutes. The resume path was proven on real
data: a run cut off at 4,096 chunks picked up exactly where it stopped.

Smoke tests: MD&A margin questions and the metadata filters work - "AI regulation,
calendar_year 2025" correctly returned **fiscal 2026** filings for ORCL / MSFT / NVDA,
which is the fiscal-to-calendar mapping (D-16) proving itself end to end.

### O-15 - Near-duplicate chunks crowd out the top-k

"competition from cloud providers building their own chips" returned the SAME MSFT
boilerplate paragraph five times, once per year 2018-2022. Risk-factor language barely
changes year to year, so without a diversity cap one company-year family fills every
slot. **Fix belongs in the qualitative path, not the store:** retrieve more than needed,
then keep at most 1-2 chunks per filing. Also seen: generic section-opening chunks
("ITEM 1A. RISK FACTORS In evaluating NVIDIA...") rank highly on broad questions.

---

## Step 10 - Folder layout (2026-10-05)

The root had grown to 20+ mixed files. Reorganised, with `git mv` so history follows:

| Folder | Holds |
|---|---|
| `scripts/` | the six pipeline scripts, run in order |
| `data/` | pipeline inputs and outputs: CSVs, `capstone.db`, `sections/`, `chroma/`, `cache/` |
| `ground_truth/` | `ground_truth_manual.csv` (hand-checked INPUT) + `ground_truth_report.csv` (output) |
| `eval/` | evaluation question sets |
| `reports/` | run logs and evaluation output |
| `analysis/` | cost model + cost analysis |
| `docs/` | proposal, earlier session handoffs |

`NOTES.md` and the new `README.md` stay at the root. **README.md carries the layout, the
run order and the conventions; this log stays the decision record.**

### D-31 - Scripts resolve the repo root themselves

```python
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # scripts/ -> root
DATA_DIR, GT_DIR, REPORTS_DIR = ROOT/"data", ROOT/"ground_truth", ROOT/"reports"
```
So a script works from any working directory, and Colab swaps in `MyDrive/capstone`
without touching anything else. Verified by running all six end to end from the new
layout: identical outputs (96 filings, 1,680 facts, 192 sections, 6,986 chunks, ground
truth 3,067 / 621 / 10-10).

### I-20 - Excel silently rewrote a pipeline CSV

`financials_long.csv` was opened and saved in Excel: dates became `12/31/2016` instead of
`2016-12-31` and `split_factor` `1.0` became `1`. Nothing broke (pandas still parsed the
US format) but every one of the 1,680 rows showed as changed in git, and a different
locale would have swapped day and month silently. Regenerated by re-running Path B.
**Browse `data/capstone.db` in DB Browser instead, or copy a CSV before opening it.**
Recorded in README.md so it does not recur.

---

## Step 11 - Working pipeline: router + retrieval + answer (2026-10-12)

New file `scripts/qa_pipeline.py`. Question -> router -> quantitative and/or qualitative
path -> synthesis. Runs end to end with no API key.

### D-34 - One `llm()` function, backend behind a constant

Both LLM calls (router, synthesis) go through it. `LLM_BACKEND = "local"` runs
**Qwen3-4B-Instruct-2507** (~8 GB fp16, fits a Colab T4); `"gemini"` swaps in a paid model
with no other change. That is what makes the free-vs-paid comparison a re-run rather than
a rewrite - and it meant the blocked API key (I-21) stopped being a blocker at all.
`CAPSTONE_LLM`, `CAPSTONE_CHROMA`, `CAPSTONE_COLLECTION` override model and store for tests.

### D-35 - The router returns a `computation`, not just a route

`value | change | percent_change | average | trend`, alongside route, tickers, years,
metric and section. This is the professor's near-identical-pairs idea made concrete:
"revenue in 2025", "how much did it grow", "by what percentage" are one metric with three
computations, and the arithmetic happens in pandas where it can be audited - never in the
model. Routes are his taxonomy: quantitative / qualitative / hybrid / **unsupported**.

### D-36 - The LLM never touches SQL or arithmetic

Parameterised templates only (metric series, ratios from `v_ratios`), filled from the
router's JSON. The model chooses WHAT to ask for; it cannot invent a column, a filter or a
figure. Values carry their unit: dollars, percentages, and percentage POINTS for a change
in a ratio.

### D-37 - Retrieval diversity cap - closes O-15

Fetch 30, allow at most 2 chunks per filing, keep 6. Without it the nearest neighbours of
a broad question are the same boilerplate paragraph from one company across five years.

### I-22 - Ratio metrics printed as zero

`gross_margin` is stored as 0.75, and the summary formatted every value with `{:,.0f}`, so
every margin change read `0 change (0 -> 0)`. Fixed with a unit-aware formatter.
Verified: MU revenue -18.4% (2022->2024), MU gross margin -5.4 pp, NVDA +14.1 pp,
NVDA diluted EPS $2.94 for calendar 2024 (matches the hand-checked anchor).

### O-16 - A small model cannot abstain, and that is the headline eval question

Plumbing was verified on CPU with **Qwen2.5-0.5B** (far too small to judge quality, large
enough to prove the wiring). It routed "What was NVIDIA's revenue in 2024?" to year 2016,
picked `gross_profit` when asked about revenue, and - worst - answered "Tesla's revenue in
2024 is around $100 billion" and forecast NVDA 2027 at $20 billion, rather than taking the
`unsupported` route. The prompt alone does not buy abstention.
**This is the baseline the abstention experiment measures against** (professor's
suggestion 5): run the same questions on 4B and on a paid model, and report accuracy
against coverage. Needs the real model before any conclusion.

### O-17 - Local Chroma copy is incomplete

`data/chroma` on the laptop has all 6,986 rows in `chroma.sqlite3` but a 423 KB index file
(should be ~30 MB) - a partial copy from Drive, so queries fail with
"Error finding id". The Drive copy is intact. Re-copy the whole folder including the
UUID-named subdirectories, which hold the actual index.

### D-52 - Synthesis sees the WHOLE retrieved chunk, not a trimmed head

*(Renumbered 2026-10-29: this was a second D-38. The three references to D-38 in
`path_a_chunks.py` all mean the character-spans decision below, which keeps the
number.)*

`synthesise()` originally truncated each passage at `[:1200]` characters, a number carried
over from the Step-4 cost model's per-call token budget (NOTES "Synthesis 1,675"). That
budget was fixed while chunk size was still a plan. Measured against the chunks actually
built: mean 2,583 chars, median 2,682, max 3,626 - because financial prose runs ~6.8
chars/word, not the ~5 the token heuristic assumes. So 380 words became ~2,580 chars, and
the cap discarded **53.8% of all passage text on 98.3% of chunks**.

The failure was invisible. Ranking used the full chunk, so a passage could be retrieved
*because of* its second half and then be handed to the model without it - producing false
abstentions ("the evidence does not answer this") and citations pointing at text the writer
never saw. A verifier reading the full chunk from Chroma would disagree with the writer in
both directions, which breaks the answer -> evidence -> verifier chain (D-10).

Replaced with `PASSAGE_CHARS = 3700`, above the longest chunk: it still guards against a
pathological chunk but never trims a normal one. Cost of the change: synthesis input rises
from ~2,200 to ~4,200 tokens - far inside Qwen3-4B's context window, and zero on the local
backend. **Relevance and answer quality are the priority at this stage; cost is revisited
after the eval numbers exist.** If the budget later needs cutting, lower `TOP_K` rather
than reinstating a per-passage trim: four whole passages beat six amputated ones.

---

## Step 12 - Evaluation groundwork: spans, citations, traces (2026-10-20)

Prerequisites for the evaluation set, built before any labelling so the labels stay valid.

### D-38 - Chunks carry character spans, and gold is a pasted quote

`chunks.csv` gains `section_file`, `char_start`, `char_end`: where the chunk sits in its
section file. Evaluation gold is therefore a **quote pasted from the section text**, which
a script locates and converts to a character span; chunk-level relevance is then derived
by span overlap.

*Why not label chunk ids:* a chunk id belongs to one chunking run. Change the chunk size
and `..._0042` is different text, so chunk-id labels would have to be redone for every
configuration in the sweep - 110 questions x 3 chunkings. Spans are chunking-independent:
label once, derive gold for any configuration.

*Why not candidate pooling:* labels made by reading the section text are
retriever-independent. Pooled candidates inherit the blind spots of whatever built the
pool, so a passage none of them surfaced is never judged and recall flatters itself.

*Implementation:* `clean_section()` now FILTERS lines while keeping each line's position,
rather than building a cleaned string. Overlap tails are located by **word-index
arithmetic**, not text search - a tail spanning a piece boundary joins with a space where
the file has a newline, so searching for its text fails (it did, on 3% of chunks).
*Verified:* chunk text is **byte-identical** to before (6,986 rows, same ids), so the
embedded store stays valid; 98.4% of spans end exactly on their own text, and the
remainder are chunks whose inherited tail begins either side of a removed furniture line -
one chunk in 6,986 has a real offset error.

### D-39 - Numbers are citable, like passages

The quant path returns `facts`: one row per figure with a key (`N1`, `N2`, ...), its
value, unit, company, calendar and fiscal year, and **the accession number it came from**.
The synthesis prompt requires `[N1]` for figures and `[chunk_id]` for text.
*Why:* the model previously echoed the numbers line - `[MSFT: 2023=$29,510,000,000]` -
which looks like a citation and verifies nothing. Now both kinds of claim can be checked
mechanically: the key must exist, and the value behind it must match what the answer says.

### D-40 - Every question writes a trace

`answer(q, trace_file=...)` appends one JSON object per question to
`reports/trace_<run>.jsonl`: router raw reply (so a parse failure is visible), the SQL and
its parameters, every fact with its source, **every retrieval candidate with the reason it
was kept or dropped**, the hits, the answer, per-stage timings and the full config.
The evaluation harness reads this file instead of re-running anything, and a retrieval
failure can be read off the trace rather than guessed at.
*Verified:* 6 hits kept from 30 candidates across 3 filings, 2 per filing, with the
dropped ones labelled "per-filing cap".

### I-23 - Local environment: a blocked scikit-learn DLL

`import sklearn` started failing with "An Application Control policy has blocked this
file" after `transformers` pulled a new version. `pip install --force-reinstall
scikit-learn` fixed it. Laptop-only; Colab is unaffected.

---

## Step 13 - The evaluation workbook (2026-10-20)

`scripts/build_eval_set.py` -> `eval/evaluation_set.xlsx`. **150 questions**: 40
quantitative, 40 qualitative, 70 hybrid, with **40 unsupported distributed 10 / 10 / 20**
so abstention is measured per question type rather than once globally.

Generated, not hand-typed, so it can be rebuilt when a label scheme changes. A1-A8,
B1-B8 and C1-C9 are ported verbatim from the preliminary quantitative draft that preceded
this workbook; the rest are drafted in the same style. Every question carries a `test`
column naming the failure it targets - for the ported ones that column is the draft's own
rationale, which is why the draft itself is no longer kept.

**73 expected values are pre-filled from `capstone.db`** - every single-company question
with a year range. Verified against the hand-checked anchors: NVDA calendar 2024 revenue
130,497,000,000, 2023->2024 change +114.2%. Multi-company and open-ended rows are left
blank deliberately: they need judgement, not a query.

Question design, beyond coverage:
- **Near-identical quadruples** (H11-H42): the same company and metric asked four ways -
  lookup, absolute change, percentage change, and "why" - so three must route
  quantitative with different `computation` values and the fourth must reach the
  narrative. 8 companies x 4. This is the professor's suggestion 3 made concrete.
- **Cross-check questions** (X1-X10): "management said results improved - is that
  consistent with the reported margin?" His suggestion 1, where the two paths can
  contradict each other.
- **Trap questions on known data issues**: ASC 606 restatements (B12, X6, X7), split
  adjustment (B10, B11), derived metrics (B14, X8), summed extension tags (B13),
  predecessor CIK (B9), Amazon's non-comparable gross margin (X9), tag switches (X10).
- **Two kinds of unsupported, scored separately**: absent from the corpus (out-of-scope
  company, year outside the window, share price, forecast) versus present in the text but
  not in the tables (AWS segment margin, customer counts) - the second must retrieve, not
  abstain.

### O-18 - 110 questions still need hand labels

`expected_filings`, `gold_quote` (pasted passage) and `gold_answer` are empty by design.
Drafted questions also assume the filing discusses the topic - that assumption is
confirmed or corrected during labelling. The quote-to-span converter is not built yet.

---

## Step 14 - Reranker, behind a toggle (2026-10-25)

Three evaluation variants agreed: **V1 dense + reranker (local, free)**, **V2 Gemini**,
**V3 Claude Haiku**. These change different things - V1 is a RETRIEVAL change, V2 and V3
are GENERATOR changes - so the model comparison holds retrieval fixed, and the retrieval
comparison is scored without any LLM at all. Otherwise a difference cannot be attributed.

### D-41 - `USE_RERANKER`, off by default

`CAPSTONE_RERANK=1` turns on `BAAI/bge-reranker-base`: Chroma returns 50 candidates
instead of 30, a cross-encoder scores each (question, passage) PAIR, and the diversity cap
then runs over the reranked order. A cross-encoder reads both texts together, so it judges
relevance directly rather than comparing two independently-made vectors - but it is far
too slow to run over a corpus, which is why it reranks a shortlist.

Every candidate now records `dense_rank`, `rank` (post-rerank) and `rerank_score`, so the
trace shows exactly what reranking moved, and the config line in each trace says which
variant produced it. Toggle, not a fork: one code path, one eval harness, three runs.

*First observation (not a result):* on "competition from cloud providers building their
own chips", the reranked top-6 came from dense ranks **16, 32, 23, 45, 47, 48** - it
reorders aggressively. Whether that is better is what the labelled set decides.

### O-19 - The diversity cap is per FILING, not per company

Same query: all candidates, before and after reranking, were Palantir - six chunks from
five different filings, each legally within `MAX_PER_FILING = 2`. For a broad question
with no ticker filter, one company can still own the whole answer.
*Fix to test in the sweep:* add `MAX_PER_TICKER` alongside `MAX_PER_FILING` and sweep
both. Not applied yet - it is a configuration question, and the labelled set should decide
it rather than my intuition.

### I-24 - I-21 was wrong: the AQ key authenticates (2026-10-25)

*What changed:* a key generated in a **brand-new AI Studio project** returns `200 OK` on
`ListModels` on **both** `v1` and `v1beta`, and completes real `generateContent` and
`embedContent` calls. Same `AQ.Ab8...` format, 53 chars, same service-account binding that
I-21 blamed. So the credential type was never the problem.

*What I-21 actually hit:* unknown, and now unrecoverable - the old key and project are
gone. Google staff on the AI Studio forum say the 401 is "not due to AQ format keys",
could not reproduce it, and believe it is account- or project-specific; their suggested
step was exactly this one, a key from a fresh project. I-21 tried a new *key* in the
existing project (attempt 7) but never a new *project*. That was the gap.

*Lesson worth more than the fix:* I-21 generalised from eight failures to a platform-wide
claim about a credential format, and the claim became the premise for D-33 and all of
`docs/embedding_backend_note.md`. Eight failures against one project is one data point
about that project. The cheap disconfirming test - a fresh project - sat untried for
three weeks because the diagnosis felt complete.

*Measured, not assumed:*

| call | result |
|---|---|
| `ListModels` v1 / v1beta | 200, 60 models visible, 46 generate + 3 embed |
| `gemini-3.5-flash-lite` generateContent | 200 in **1.2s** |
| `gemini-3.7-flash` generateContent | 200 in **96s**, and a 503 "high demand" on the first try |
| `gemini-embedding-001` embedContent, 1536 dims | 200 in 0.3s |

*The new constraint is latency, not auth.* `gemini-3.7-flash` is the model named in
`qa_pipeline.py`, and at ~96s per call with intermittent 503s it cannot carry a
150-question eval (D-41's three variants would take hours per run). `gemini-3.5-flash-lite`
is ~80x faster on the same trivial prompt and is also the cheaper row in Fork E
(`$0.30/$2.50` vs `$0.75/$3.75`, both doubling 2027-01-01 per C-2). Whether flash-lite is
*good enough* on answer quality is a question for the labelled set, not for me - the same
discipline O-19 and D-41 apply to the retrieval knobs.

*Still open:* whether to re-embed the corpus with `gemini-embedding-001` now that it is
reachable. That is a real option rather than a blocked one, but it is 6,986 API calls, a
new Chroma collection (D-33 - vectors from different models cannot be mixed), and a
rewrite of `docs/embedding_backend_note.md`, whose entire argument rests on "Gemini
embeddings could not be produced at all". The local bge-large store is built, measured and
free; a head-to-head is now *possible*, which is not the same as *on the critical path*.

---

## Step 15 - Labelling aid: the evidence, not the labels (2026-10-26)

`scripts/label_helper.py`. Six commands over the question set and the section text:
`filings` (accession numbers per question), `audit` (does the topic appear at all),
`show` / `pack` (candidate passages), `dump` (the whole section), `check` (pasted quote ->
character span -> chunk-level gold). It writes no answers: `gold_quote` and `gold_answer`
stay hand-made, which is the point of O-18.

### D-42 - The aid is LEXICAL, and that is a deliberate limit

Candidates are found by term matching over `data/sections/`, never by the dense retriever
under test, so labels do not inherit the embedding model's blind spots - EVALUATION_PLAN's
"no candidate pooling" rule. The honest caveat for the write-up: a lexical aid shares a
blind spot with BM25, so of all the Phase 4 comparisons, hybrid BM25 + dense is the one
this tooling could flatter. Dense retrieval and reranking are unaffected. Every pack
carries the span offsets and the whole section is one `dump` away, so a quote can always
be found by reading instead of matching.

### I-25 - Sections are single-newline paragraphs, and recent risk factors are 1,000 words

First run returned zero candidates for L1, L6, L12, L29 and H7 - all five topics that
plainly are in those filings. Two causes, both in the splitter rather than the corpus:
paragraphs in `data/sections/*.txt` are separated by **single** newlines (I-19 hit this
from the other side), and the recent filings put an entire risk factor in one 500-1,000
word paragraph, which no quotable-passage band would accept. Fixed by splitting on single
newlines and cutting long paragraphs into ~110-word sentence windows. After the fix all 51
quote-needing questions have candidates and none is left unsupported.

*The lesson is I-24's again, one step earlier:* "the filing does not discuss this" was the
appealing reading of an empty result, and it was wrong five times out of five. An empty
candidate list now falls back to a one-term search rather than reporting nothing.

### D-43 - Only 51 questions need a `gold_quote`, not 110

O-18 said 110 questions still need hand labels. Counting what each row can actually be
graded against:

| rows | what gold is | n |
|---|---|---|
| qualitative route | a pasted passage | 30 + C9 |
| hybrid, `expected_section` = mda / risk_factors (the "why" and X rows) | a passage **and** a value | 20 |
| hybrid, `expected_section` = any (lookup / change / percent_change) | a SQL row, citable since D-39 | 30 |
| quantitative route | a value from the database | 29 |

A hybrid lookup such as H11 "What was NVIDIA's revenue in 2024?" has no narrative to
quote: the number lives in the income statement, which is **Item 8 and not indexed at
all** - only Item 1A and Item 7 are. Labelling it would invent work and record a passage
the retriever is not meant to find. So the labelling job is **51 quotes + 51 gold answers**,
and chunk-level recall is reported over those 51, not over "all 110 answerable" as
EVALUATION_PLAN Phase 1 states. The plan's table should be corrected rather than the
corpus extended.

### O-20 - Seven quant rows still need a basis decision, not a query

B1, B3, B4, B5, B6, B7, B18 are blank because each needs a judgement: a series versus one
value (B4, B5), unweighted mean of margins versus aggregate-over-aggregate (B7), which
companies "the cloud group" names (B18, which today means AMZN + ORCL and silently
excludes MSFT and GOOGL). Candidate values and the judgement each one needs are in
`reports/label_quant_blanks.md`. Two carry a data caveat worth keeping as part of the
expected answer: B1 compares NVDA **fiscal 2025** with AMD fiscal 2024, and B6 ranks
**nine** companies (PLTR has no 2017 filing) across a tag switch in seven of them
(`same_concept = 0`) - which makes B6 a second X10.

### O-21 - C9 is on the quant sheet with a qualitative route and a filled value

`expected_route = qualitative`, `expected_value = 0.449261`. One of the two is wrong: if
the row grades a passage it should not carry a value to match, and if it grades a value it
is not a qualitative question. It is the only row in the workbook with that combination.

---

## Step 16 - Provenance audit: what `source_accn != accession_number` actually means (2026-10-27)

Your check, not mine: `financials_long.csv` has **161 facts of 1,680** where the figure's
`source_accn` is not the filing the row is attributed to, and **81 of those have
`restated = False`** - so "it is a restatement" explains only half of them. Decomposed, it
comes out exactly:

| bucket | n | metric |
|---|---|---|
| identical reprint taken from a later filing | 54 | `eps_diluted` |
| split-adjusted: `value` differs, `value_as_reported` does not | 16 | `eps_diluted` |
| **the period's own filing never reported it under a mapped tag** | **11** | 7 USD, 2 `eps_diluted`, 2 `diluted_shares` |

54 + 16 + 11 = 81. The other 80 are genuine restatements, as expected.

### Why `eps_diluted` sources from a later filing: `resolve_tags` skips the tie-break

In `path_b_financials.py`, the selector prefers the most precise figure and then, among
equals, **the period's own 10-K** - so the source only points elsewhere when the figure
changed or got more precise (I-8, and the fix for I-10). That whole branch is guarded by
`if unit != "USD/shares"`, so per-share figures always take the most recently filed
reprint. AMD shows it mechanically: calendar 2016 EPS sourced from the 10-K filed
2019-02-08, 2018 from 2021-01-29, 2019 from 2022-02-03 - one cycle later each time, every
value identical.

**Not a bug, and worth keeping.** `split_factor` is assigned from `src_filed <= before`
(D-18), so taking the newest reprint lands per-share figures on the latest split basis with
no conversion at all. Applying the own-filing tie-break here would source every pre-split
EPS from its own filing and then need the divide - a second chance to get it wrong. The 16
split-adjusted rows are the ones with no later reprint available (AMZN 20:1, AVGO 10:1,
GOOGL 20:1, NVDA 4:1 then 10:1, compounding to 40x for 2016-2018). `restated` is False on
them because it compares as-reported against `value_latest`, *before* the split divide,
which is right: a split is not a restatement.

What is misleading is only the word. For per-share metrics `source_accn` means "the reprint
this came from", not "the first filing to report it".

### I-26 - `restated = False` hides "could not compare" inside "compared and equal"

```python
restated = pd.notna(a) and pd.notna(l) and not same_figure(a, l, u)
```

If the period's own filing used no mapped tag for that metric, `value_as_reported` is NaN
and `restated` is False **by construction**. All 11 null-as-reported facts are therefore
mismatches - not a coincidence but a tautology: with no own-filing value, the figure can
only have come from somewhere else. The flag cannot distinguish the two cases, and it is
the one place in Path B where a silence reads as a pass.

Four causes behind the 11, each a different gap:

| facts | cause |
|---|---|
| ORCL `cost_of_revenue` 2016, 2017 | the summed extension tags (Oracle reports no total) are only formable from the later filing; the two `gross_profit` rows are **derived** from them and inherit it - 4 of the 7 USD rows |
| META `long_term_debt` 2021 = 0 | Meta had no long-term debt until the August 2022 bond issue, so the 2021 10-K tags nothing and the zero is the 2022 10-K's comparative |
| NVDA `long_term_debt` 2019, AMZN `capex` 2017 | the own filing used a tag outside the mapping; the preferred concept appears only later |
| GOOGL `eps_diluted` 2016, 2017 and `diluted_shares` 2022, 2023 | all four Alphabet, all `WeightedAverageNumberOfDilutedSharesOutstanding` - see O-22 |

*And a null does NOT mean the number is missing from the 10-K.* Path B never parses the
document: it reads SEC's `companyfacts` JSON, one bundle per CIK holding every XBRL fact
every filing ever tagged, each stamped with the `accn` that filed it. A 10-K tags its own
comparatives, so a 2019 filing contributes facts whose period `end` is 2017. `resolve_tags`
then walks the 96 index filings and takes the pooled facts with `end == report_date`:
`own` (same accn) fills `value_as_reported`, the selected one fills `value` and
`source_accn`, and the row survives if **either** exists. So a row needs no fact from the
filing it is attributed to - it is a fact about the PERIOD, attributed to that period's
10-K as its subject.

Amazon's 2017 capex proves what the null really means. The own 2017 10-K reported
11,955,000,000 - tagged `PaymentsForProceedsFromProductiveAssets`, which is not in the
mapping. The 2018 and 2019 10-Ks tag the identical figure as
`PaymentsToAcquireProductiveAssets`, which is. The number was in the filing all along, and
`value_as_reported` is null because of the concept it was tagged with, not because the
figure was absent. META 2021 long-term debt is the opposite case and genuinely absent: only
the 2022 10-K tags `LongTermDebtNoncurrent` for end-2021, and it tags it **0**, because
Meta had no long-term debt until the August 2022 bond issue.

*Fix:* one column, `own_reported` (or make `restated` three-state). The Step 5 risk query
already flags these rows via `value_as_reported.isna()`; it just cannot say why they are
risky, and neither can anything reading the database. The fix also wants a second look at
`METRICS["capex"]["tags"]`: adding `PaymentsForProceedsFromProductiveAssets` would recover
AMZN's own-filing value, and the unmapped-tag discovery report (Step 5) covers
`EXTENSION_TAGS` only - standard us-gaap tags outside the list are invisible to it.

### O-22 - Four Alphabet nulls on one concept family

Four of the 11 are GOOGL and all four are the diluted share / EPS concept. Measured in the
cached `companyfacts`: for end-2022, Alphabet's own 10-K (`0001652044-23-000016`) tags
`EarningsPerShareDiluted` but **no** `WeightedAverageNumberOfDilutedSharesOutstanding` at
all; the 2024 10-K (`0001652044-25-000014`, filed 2025-02-05) is the first to carry it, as
a comparative. So this is not our mapping being wrong - the fact is not in the pool under
any share-count tag until three years later.

Measured across every GOOGL 10-K fact in the cache, the gap is a **tagging timeline**, not
a one-off:

| tag | first filing carrying an undimensioned fact | covers |
|---|---|---|
| `EarningsPerShareDiluted` | FY2018 10-K, filed 2019-02-05 | 2016 onward (2013-2014 come from the FY2015 10-K; **2015 is missing entirely**) |
| `WeightedAverageNumberOfDilutedSharesOutstanding` | FY2024 10-K, filed 2025-02-05 | 2022 onward |

So calendar 2016 and 2017 EPS exist only as comparatives in filings from 2019 and 2020, and
the diluted share count only in filings from 2025 and 2026 - exactly what the four rows'
`source_accn` says. The same pool shows the 20:1 split from both sides: 2020 EPS is 58.61 in
filings up to 2022 and 2.93 in the one filed 2023-02-03; 2021 is 112.20, then 5.61.

*Cause, now confirmed (2026-10-28).* The hypothesis was right. Read straight out of
Alphabet's own cached XBRL instances, every `EarningsPerShareDiluted` fact in the FY2016
and FY2017 10-Ks carries `StatementClassOfStockAxis` - there is no undimensioned one:

| filing | undimensioned EPS | dimensional EPS |
|---|---|---|
| FY2016 10-K `0001652044-17-000008` | **none** | 20.57 / 24.34 / 22.84 / 27.85 |
| FY2017 10-K `0001652044-18-000007` | **none** | 24.34 / 22.84 / 27.85 / 18.00 |
| FY2018 10-K `0001652044-19-000004` | 27.85 / 18.00 / 43.70 | the same, also tagged |

The FY2018 10-K is where Alphabet began tagging the consolidated figure *both* ways, which
is exactly where `companyfacts` starts carrying it (filed 2019-02-05). `companyfacts` drops
dimensional facts, so the figure exists in the document and not in the API. The two
`diluted_shares` nulls (2022, 2023) are presumed the same; their instances are not cached. Not fixed; it changes four values' provenance, no value - **except** that GOOGL 2016
and 2017 EPS have no `value_as_reported` at all, so the database cannot show what those
filings printed (27.85 and 18.00). `value` is 1.3925 and 0.90, the 20:1-adjusted basis,
which appears in no document ever filed. That is B10's trap without B10's fallback: for
NVDA and AMZN the as-reported figure sits beside the adjusted one; for Alphabet it does
not.

### D-44 - The numeric citation should carry `source_accn`, and for 11 facts must

`qa_pipeline.py` prints `- source: accession {accession_number}` for every figure, and
`accession_number` is the filing the row is *about*: one per company-year, always. The
views cannot do better - `v_financials_wide` and `v_ratios` expose only that column, and
`v_growth` exposes no accession at all, just `same_concept`. `financial_facts` has
`source_accn`, `source_filed`, `concept_used` and `tag_conflict`, and the quant branch
selects `restated, derived, note, accession_number` - dropping the provenance one line
before it is needed.

For the 80 restated facts the cited filing contains a *different* number. For the 11
null-as-reported facts it did not TAG the figure - which is absence for META 2021 (no
long-term debt existed) but not for AMZN capex 2017, where the figure is printed in the
filing under an unmapped concept. A citation check should therefore say "the cited filing
did not report this figure under the concept behind the value", not "does not contain it". So a citation-validity check for numbers - cited accession must
actually contain the figure - is an eval result with teeth rather than a formality, and it
is a string operation needing no labels and no key. Decision: carry `source_accn` and
`source_filed` through the quant branch and cite them, keeping `accession_number` labelled
as the subject filing; for the ratio and growth paths, join back to `financial_facts` for
the components instead of attaching one accession to two inputs. **Not yet applied.**

## Step 17 - The per-share basis question (2026-10-27)

### I-27 - `split_factor > 1` is an exact test for "this number was printed nowhere"

Every per-share and share-count fact whose `value` differs from its `value_as_reported`
was checked against the cached `companyfacts` pool for its company: for the fact's own
`concept_used` and `period_end`, does **any** 10-K ever filed report `value`? 53 facts
differ; the answer splits with no exceptions either way:

| `split_factor` | facts | `value` found in a filing |
|---|---|---|
| `> 1` | 34 | **none** |
| `= 1` | 19 | **all 19**, with accession and filing date |

The reason is D-18's design, not a defect. When `split_factor = 1` the stored `value` is a
verbatim reprint lifted from the newest filing that carried the period - AMZN's 2021
diluted share count, 10,296,000,000, is printed twice in `0001018724-23-000004`
(2023-02-03). When `split_factor > 1` the stored `value` is *our own arithmetic*,
`source value / split_factor`, applied because a split landed after the source filing. The
quotient is a basis no filing has ever been written on: NVDA calendar 2020 diluted EPS is
6.90 in its own 10-K, 1.73 in the FY2023 10-K after the 4:1, and 0.173 only in this
database after the 10:1 is applied on top.

So the column that looks like bookkeeping is the citability flag. `restated` is not (I-26),
and `derived` is about identities, not splits.

### D-45 - Per-share gold is the current-basis `value`; the citation carries the split

Three of the 150 questions touch per-share data, so this costs one cell and a rule:

| id | question | `expected_value` now | as-reported | `split_factor` | citable? |
|---|---|---|---|---|---|
| B10 | NVIDIA diluted EPS 2020 | 0.173 | **6.90** | 10 | **no** |
| B11 | Amazon diluted shares 2021 | 10,296,000,000 | 515,000,000 | 1 | yes, `0001018724-23-000004` |
| C5 | Google diluted share count 2019 | *(unsupported)* | - | - | correctly unsupported |

C5 needs no change and is now independently confirmed: undimensioned
`WeightedAverageNumberOfDilutedSharesOutstanding` first appears in Alphabet's FY2024 10-K
and covers 2022 onward (O-22), so 2019 is absent from the corpus, not merely unretrieved.

B11 needs no change either - its gold is a figure a filing prints, even though it is the
adjusted one. Only **B10** is actually broken, and it is broken in the way the eval is
least able to see: a grader scoring 0.173 correct is scoring a number that cannot be
cited, while D-40's citation check would mark the same answer unsupported. The eval would
contradict itself on one row.

Decision (user, 2026-10-27): `expected_value` stays the current-basis `value`. A question
asked today about NVIDIA's 2020 EPS should be answered on the basis a reader holds today,
and the database is built that way throughout - D-17 takes the latest figure for every
metric, not per-share ones only. B10 keeps **0.173**, B11 keeps 10,296,000,000, and the
as-reported figure goes into `expected_value_alt` with `expected_basis = as_reported`, the
reverse of the columns' first draft.

What this changes is the citation, not the value. The rule "cite the accession that holds
the number" works for the 19 reprints and is impossible for the 34 split-adjusted facts
(I-27): `source_accn` reports `value * split_factor`, so citing it bare would be a citation
that fails its own check. Those facts need a two-part citation, the same shape `derived`
facts need - a figure assembled from a document rather than copied out of one:

> NVIDIA diluted EPS, calendar 2020: **0.173**. Reported as 1.73 in the FY2023 10-K
> (`0001045810-23-000017`, filed 2023-02-24), adjusted here for the 10:1 split of June
> 2024. The filing for the year itself (`0001045810-21-000010`) reports 6.90.

So D-44's SELECT needs `split_factor` alongside `source_accn` and `source_filed`, and the
citation check must treat `value * split_factor` as the string to look for whenever
`split_factor != 1`. Without that, B10 fails a check that is wrong rather than catching
anything.

Two properties of `value` that hold up under test and make this safe. `split_factor` never
disagrees between `eps_diluted` and `diluted_shares` within a company-year (90 pairs, zero
disagreements), because it is keyed on `source_filed` and both come from the same pool; and
`eps_diluted * diluted_shares` lands within 2% of `net_income` for 84 of those 90. The six
that do not are AVGO's preferred dividends and AMD's 2017 two-decimal loss, not split
artifacts. One caveat worth stating in an answer: dividing a figure printed to two decimals
by 40 yields 0.06425, four decimals of apparent precision over a true granularity of
+/-0.000125. The basis is right; the digits past the third are an artifact of the division.

GOOGL 2016 and 2017 EPS now need no fallback: `value` is 1.3925 and 0.90 and is the gold,
while the missing `value_as_reported` (O-22) only empties `expected_value_alt`. Their
citation is the two-part kind above, and the "filing for the year itself" clause has to be
dropped for them - those filings tagged nothing. **Not yet applied to the workbook** - it is
open in Excel, and `expected_value` is generated data the generator should write, not a
hand edit (I-20).

### D-46 - One figure, several citations (D-44 applied)

The quant branch now selects `value_as_reported`, `split_factor`, `source_accn`,
`source_filed`, `concept_as_reported`, `concept_used` and `tag_conflict`, and every figure
carries a `citations` list instead of one accession. Six roles, each either naming a filing
and the figure THAT filing prints, or saying plainly that no filing prints it:

| role | when | carries |
|---|---|---|
| `subject` | always | the filing for the year, and its own `value_as_reported` |
| `source` | `source_accn != accession_number` | the filing the value came from, its figure, its date |
| `split` | `split_factor != 1` | no accession: the conversion, and that no filing prints this |
| `component` | view metrics, and `derived` facts with public operands | each input, its value, its filing |
| `formula` | `derived` with `_`-prefixed operands | the expression; those operands are not kept as metrics |
| `operand` | `derived`, from `component_accns` | each operand's own filing and date (D-47) |
| `revision` | subject = source, figures differ, no split | that the recomputation's provenance is incomplete (O-23) |

Swept all 24 metrics over 2016-2025: 2,256 figures, every one with at least one citation,
every citation except `split` carrying an accession. The patterns that occur:

```
 1386  subject                                    (lifted straight from its own filing)
  508  subject + component + component            (a two-input ratio)
  132  subject + source                           (restated)
   96  subject + component x3                     (fcf_margin)
   77  subject + formula + operand + operand      (derived from internal operands)
   22  subject + source + split                   (restated AND split-adjusted)
   14  subject + split                            (split-adjusted, same filing)
   10  subject + component                        (a ratio with one input missing)
    9  subject + source + formula + operand x2
    2  subject + source + component + component
```

What the LLM now receives for B10, where one figure needs three citations:

```
[N1] NVDA eps_diluted, calendar 2020 (fiscal 2021): $0.173
       - subject: accession 0001045810-21-000010 reports $6.90 (the filing for this year)
       - source: accession 0001045810-23-000017, filed 2023-02-24 reports $1.73
       - split: no filing reports $0.173 (converted by 10:1 for a stock split after
         2023-02-24; no filing prints this figure)
```

Two smaller fixes rode along. `fmt` printed per-share values to two decimals, which turned
0.173 into `$0.17` - a split-adjusted figure needs a third decimal to exist at all, so
values below 1 now get three. And the ratio branch's `subject` citation used to claim the
filing "did not report this figure", which is true but misleading for a number that is
computed by construction; it now says so.

### D-47 - A derived fact names every operand's filing (O-23 closed)

`path_b_financials.py` builds a derived value from the latest figure for each operand but
stamps the row with the FIRST operand's accession ("Provenance is taken from the first
operand", line 507). When a later operand moves, the total changes while the citation keeps
pointing at the original filing - so `accession_number` and `source_accn` are equal and the
two figures still differ, with nothing in the row explaining it. Four facts: AMD and ORCL
`liabilities` 2016, GOOGL `sga` 2017 and 2018.

The 14 non-derived rows in the same shape are not a defect - they are split-adjusted share
counts whose subject filing is also the source, which the `split` citation already covers.

Fixed, and the fix is two changes in `derive_metric`. Provenance now follows the operand
whose source filing is NEWEST rather than the first one, because the newest operand is what
moved the sum. And a new column, `component_accns`, records every operand with its own
filing and date - `_sales_marketing=0001652044-19-000004@2019-02-05;
_g_and_a=0001652044-21-000010@2021-02-03` - because a derived figure is only as citable as
its least citable input. `qa_pipeline.py` reads it and emits one `operand` citation per
input; operand lists come from `concept_used`, not `concept_as_reported`, which is null
exactly when the filing did not report the total - the case that needs the operands most.

Path B and `load_sql.py` re-ran from the caches. 1,680 rows as before, no value changed:
`value`, `value_as_reported`, `restated`, `derived`, `split_factor` and `concept_used` are
identical row for row. Six derived rows changed `source_accn` and `source_filed` - the four
above plus AMD and ORCL `liabilities` 2017, where the first operand was not the newest but
the two figures happened to agree. All three ground-truth levels still pass (3,067/3,067 at
level 1, 621/621 visible in the filing text at level 2, 10/10 hand-checked at level 3), and
no fact now has `accession_number = source_accn` with differing figures.

The `revision` role stays in the pipeline as a guard. It fires on nothing today; if a
future change reintroduces a figure whose movement is unrecorded, it will say so instead of
printing one accession against two numbers.

A side effect worth having: `visible_text` now reads the raw HTML Path A already caches
under `data/cache/filings` instead of re-fetching, so Path B re-runs completely offline.
That was the only network call left in the script once `companyfacts` and the 51 XBRL
instances were cached.

### D-48 - `restated_in`: the first filing to carry the value, beside the newest

`source_accn` answers "where does this figure stand today" - the newest 10-K reporting it.
That is the right anchor for `value` (D-17), and it is verified: for all 1,511 plain tagged
facts the cited filing does report the stored figure (1,496 standard tags checked against
`companyfacts`, 15 extension tags against the cached XBRL instances; the 169 that cannot
are the derived sums, the split-adjusted and the never-tagged, each already carrying its
own citation role). But it does not answer "where did this figure enter the record", and
those are different filings whenever a later 10-K reprints a restated comparative unchanged.

`restated_in` / `restated_in_filed` is the FIRST filing in the pool carrying the headline
value. Not "the filing that restated it": a figure can be restated twice, and then that
phrase names a figure already superseded. Exactly one fact in the corpus is:

```
AMZN 2016 cash_from_ops
  2017-02-10  0001018724-17-000011   16,443,000,000   as first filed
  2018-02-02  0001018724-18-000005   17,272,000,000   restated
  2019-02-01  0001018724-19-000004   17,203,000,000   restated AGAIN - what we store
```

Citing the filing that first *changed* the number would cite 17,272, which Amazon itself
superseded a year later. "First filing carrying the value we store" gives 2019-02-01, and
is unambiguous for all 1,554 tagged facts.

How the three provenance columns divide the tagged rows:

| | rows |
|---|---|
| `restated_in` = `source_accn` - nothing reprinted it | 1,445 |
| `restated_in` = `accession_number` - it is the year's own filing | 70 |
| distinct from both - the pipeline emits an `entered` citation | 39 |

Derived rows get no `restated_in`: a computed total appears in no filing, so there is no
first filing to carry it, and `component_accns` already names each operand's (O-23/D-47).
That absence arrives as a float `NaN`, which is **truthy** - the first version of the
citation guard tested `if entered` and emitted 126 `entered` citations whose accession was
the string "nan". Caught by widening the sweep's own check from "is the accession empty" to
"is it a real accession string"; a check that only tests for emptiness will pass a NaN
every time.

What NVIDIA's calendar-2020 EPS now reads as, with all three bases traceable:

```
[N1] NVDA eps_diluted, calendar 2020 (fiscal 2021): $0.173
       - subject: accession 0001045810-21-000010 reports $6.90 (the filing for this year)
       - source: accession 0001045810-23-000017, filed 2023-02-24 reports $1.73
                 (the most recent filing carrying this value)
       - entered: accession 0001045810-22-000036, filed 2022-03-18 reports $1.73
                 (the first filing to carry this value)
       - split: no filing reports $0.173 (converted by 10:1 for a stock split after
                2023-02-24; no filing prints this figure)
```

Path B and `load_sql.py` re-ran from the caches: 1,680 rows, every value identical, all
three ground-truth levels passing (3,067/3,067, 621/621, 10/10). The sweep over 24 metrics
and 2,256 figures reports no citation without a real accession.

A measurement correction worth keeping, because it would mislead anyone repeating it. A
first pass at counting restatements found 15 figures changed twice; it was wrong. The
fact pool a 10-K files includes Q4 figures sharing the fiscal year's end date, so
`end == period_end` alone mixes quarterly and annual facts - AMD's 2017 net income looks
like 61 -> -19 -> -33 when the annual series is 43 -> -33 -> -33. Filtering durations to
300-400 days, as `tag_facts` already does, gives 1,242 unchanged / 62 changed once /
1 changed twice.

## Step 18 - Scope and the as-reported gaps (2026-10-28)

### O-24 - An automatic citation check is future scope, not this phase

D-44 argued that checking a numeric citation - does the cited filing actually contain the
figure? - is an eval result with teeth, needing no labels and no API key. D-46 built the
citations and the check was run once, by hand, over all 24 metrics and 2,256 figures: no
citation without a real accession, and every one of the 1,511 plain tagged facts verified
against its source.

That was a one-off script, not a repo check. Making it permanent - a fourth ground-truth
level in `path_b_financials.py`, or a step in the eval harness, that fails loudly when a
citation stops resolving - is **deliberately out of scope for this phase**. Recorded here
so it is a decision rather than an oversight. The one-off result stands as evidence for
the write-up; what is missing is the regression guard.

### I-28 - Four of the eleven as-reported nulls are tag gaps, and two are not

Each of the 11 facts with no `value_as_reported` was checked against its own filing's
cached XBRL instance (NOTES I-26 lists why the column matters). They are not one problem:

| fact | what its own filing tags | fillable? |
|---|---|---|
| AMZN 2017 capex | `PaymentsForProceedsFromProductiveAssets` = 11,955,000,000 | **yes** - exact, one tag to map |
| NVDA 2019 long-term debt | `LongTermDebt` = 1,991,000,000 | **yes** - exact, but see below |
| GOOGL 2016 / 2017 EPS | `EarningsPerShareDiluted`, dimensional only (O-22) | yes, but needs an axis rule |
| GOOGL 2022 / 2023 diluted shares | instance not cached | unknown |
| ORCL 2016 / 2017 cost of revenue | different extension tags (below) | not mechanically |
| ORCL 2016 / 2017 gross profit | derived from the two above | follows them |
| META 2021 long-term debt | nothing - Meta had no long-term debt | **genuine**, leave it |

`PaymentsForProceedsFromProductiveAssets` is a *net* concept ("payments for (proceeds
from)") where the mapped `PaymentsToAcquireProductiveAssets` is gross. Amazon uses it as
its capex line and the value matches to the dollar, so mapping it is right for Amazon -
but it is the kind of tag that could mean something else elsewhere, so it goes last in the
priority list where it is reached only when nothing above it is present.

The NVDA case needs the same care for a different reason. `LongTermDebt` is total debt,
current portion included; `LongTermDebtNoncurrent` is not. They are equal in FY2020
because NVIDIA had no current portion that year. Adding `LongTermDebt` as a lowest-priority
fallback fills this cell exactly, and the identity checks in section 6 would catch a year
where the two diverge - but it is a change of meaning, not just of name.

**Oracle is not a tag rename.** The FY2017 10-K splits its cloud cost line three ways
(`CloudSoftwareAsServiceExpenses` 1,285M, `CloudPlatformAsServiceAndInfrastructureAsService
Expenses` 678M, plus `CostOfServices` 2,801M, `CostOfServicesMaintenanceCosts` 1,052M and
`HardwareExpenses` 1,653M). The configured parts expect the later shape, a single
`CloudServicesAndLicenseSupportExpenses`, which the FY2018 10-K does use. Summing the
FY2017 names gives **7,469M** against the 7,452M we store from a later filing - a 17M gap
that is a reclassification, not an error. So the as-reported value is recoverable, it would
correctly set `restated = True`, and it needs the printed income statement read to confirm
which lines belong. Not a mechanical fix.

*Method note, worth keeping.* Searching for combinations of tags that sum to the target was
a dead end: for Oracle FY2017 it returned **eleven** matches, including
`IncomeTaxReconciliation... + InterestExpense + AllocatedShareBasedCompensation... +
OperatingLeasesRentExpenseNet`. With two dozen candidate values, something will always add
up. The tags have to come from the statement, not from arithmetic.

### D-49 - What the corpus cannot answer, and why - a stated limitation of the report

Agreed on 2026-10-28: the coverage gaps go in the final report as a known limitation, not
as something to fix. The numbers, measured rather than estimated:

| | cells |
|---|---|
| possible (18 fact metrics x 96 filings) | 1,728 |
| carrying a value | **1,680** (97.2%) |
| carrying a value but no `value_as_reported` | 11 (0.65%) |
| `value` null | **0** |

Of the 48 cells with no fact at all, each was checked against its own filing's cached XBRL
instance:

| | cells | meaning |
|---|---|---|
| tagged, but **dimensionally** | **3** | the figure is in the filing; `companyfacts` drops it |
| not tagged at all | 22 | the company genuinely does not report it |
| instance not cached | 23 | unverified - needs the other 45 instances |

The 22 are facts about the companies, not defects: Meta carries no inventory, Palantir
neither inventory nor long-term debt, and Amazon reports "Technology and content" where
the taxonomy expects research and development. The 3 are Alphabet's diluted share counts
for 2016-2018, tagged under `StatementClassOfStockAxis` (O-22).

**The claim that holds, and the one that does not.** The database is *incomplete*, never
*incorrect*, and that is structural rather than lucky. An undimensioned XBRL fact is the
consolidated total by definition; dimensions only ever narrow a fact, to a share class, a
segment, a geography. Reading only undimensioned facts therefore cannot mistake a segment
figure for a company total - the failure mode is silence. Reading the instances directly
and taking any matching tag, which is the obvious "more complete" alternative, is what
would introduce wrong numbers. This is worth stating positively in the report: the source
choice is a safety property.

What cannot be claimed is that all 48 are understood. 23 are unverified, and verifying
them means caching the remaining 45 XBRL instances. The report should say 3 confirmed and
23 unchecked, not round it to "a handful".

This refines **O-12**, which said the remaining gaps were genuine absences. Mostly true -
but not for Alphabet's share counts, which are in the document and out of the API.

*It does not damage the evaluation.* C5 ("Google's diluted share count in 2019") is already
written as unsupported, and its `test` column already says "per share class pre-2022
(O-12); do not sum or guess a class". That is right for a reason deeper than our pipeline:
Alphabet's FY2016 computation shows 345,131 / 48,859 / 353,575 shares across the three
classes, which do not combine into a consolidated figure by any naive route. A system that
summed them would be wrong about Alphabet, not merely about our tables.

## Step 19 - The repo, Colab, and three bugs that only appear there (2026-10-29)

The code moved to `github.com/mkgo2/Financial_RAG_Verification` (private, `master`) so that
Colab can pull it instead of the scripts being pasted into cells by hand. `README.md` has
the workflow; this records the decisions and what broke.

### D-50 - Code on `/content`, data on Drive - and the split was already free

Colab clones the repo to `/content/capstone-code` each runtime and leaves every output
under `MyDrive/capstone`. This needed no change to the pipeline, because the scripts set

```python
ROOT = "/content/drive/MyDrive/capstone"
```

outright when they detect Colab, rather than deriving it from the script's own location.
Had `ROOT` been computed from `__file__`, cloning to `/content` would have scattered the
data there and lost it on every disconnect. The code is disposable; the data is not. The
repo must never be cloned into Drive - I-15 (SQLite and Chroma built on a Drive mount come
out empty) is why `load_sql.py` and `path_a_embed.py` build under `/content` and copy
afterwards.

### I-29 - `drive.mount()` cannot work in a subprocess, and the preamble hid why

Every script carried the same preamble:

```python
try:
    from google.colab import drive
    drive.mount("/content/drive")
    ROOT, IN_COLAB = "/content/drive/MyDrive/capstone", True
except ImportError:
    ROOT = ...
```

Run from a notebook cell that is fine. Run as `!python scripts/x.py` it is not:
`drive.mount()` asks the Colab frontend for access **through the IPython kernel**, and a
subprocess has none, so it dies with `AttributeError: 'NoneType' object has no attribute
'kernel'`. The `except ImportError` never fires, because the import *succeeded* -
`google.colab` is installed in the subprocess too. So the local fallback was unreachable
and the stage died on its first line.

Fixed in all nine scripts: detect Colab by the import alone, and mount only when
`/content/drive/MyDrive` is not already there. The notebook mounts once from a cell, where
there is a kernel, and every subprocess afterwards uses that mount. **Run the notebook's
environment cell before any stage** - that was always implied and is now load-bearing.

### I-30 - `dtype="auto"` asks the model, and a T4 cannot answer bfloat16

`qa_pipeline.py` loaded Qwen3-4B with `dtype="auto"`, which takes the dtype from the model
config. Qwen3 asks for bfloat16; a T4 is compute capability 7.5 and has no hardware support
for it, so it falls back to something very slow or dies on a single op. It now asks the
device instead - `torch.cuda.is_bf16_supported()` - and a T4 gets float16 while an A100 or
L4 keeps bfloat16. The free Colab GPU is the one the evaluation will actually run on, so
the default has to be right for it.

### I-31 - A Colab push reverted three weeks of work, from a stale copy on Drive

The notebook's copy-back cell copied `data/financials_long.csv` from Drive into the clone
and `commit -am` committed it. Drive's copy was the one Colab had last written - in early
October - so the file went back to its 2026-10-05 shape and silently lost `restated_in`,
`restated_in_filed` and `component_accns`: all of D-47 and D-48. Nothing in that run had
produced anything to refresh; it had died on `ingestion_pipeline.py` (I-29) before the
first stage finished.

| commit | date | columns |
|---|---|---|
| `43db7e0` | 2026-10-05 | 24 |
| `90ebd77` | 2026-10-27 | **27** |
| `afb4d04` | 2026-10-29 | 24 |

Two causes, both mine. The cell assumed Drive was the fresher copy, which is only true for
files Colab wrote most recently - and `financials_long.csv` had been rebuilt *locally* on
the 27th and 28th. And `commit -am` sweeps up every tracked modification, so nobody had to
look at what was going up.

The guard is structural, not chronological: **refuse any copy that would drop a column or a
row**, and name what it would drop. Modification times are useless here - a fresh clone
stamps every repo file with the clone time, so Drive always looks older by mtime and the
check would skip everything. The push cell now stages the copied files by name.

The deeper lesson is about tracking build outputs in git while keeping a second copy on
Drive: two sources of truth for a derived file, with a one-directional, blind sync. The
commit message said "Refresh pipeline outputs from a Colab run" and was literally true. It
refreshed the repo *from Drive*. Nothing recorded that Drive was behind.

### D-51 - Traces stay out of git

`qa_pipeline.py` writes `reports/trace_<timestamp>.jsonl` under `REPORTS_DIR`, which is
Drive in Colab. Those are not in the copy-back list and so never reach the repo on their
own. Decided: keep it that way - they are large and regenerable. The exception worth making
by hand is the run a report actually cites, since a trace tied to a known commit is the
evidence behind any claim about how the system answered.

### I-32 - `expected_filings` is complete on the `quant` sheet, and B6 ranks nine companies

All 40 rows now carry their filings. Twenty-two came from `reports/label_filings.csv`,
which resolves ticker and calendar year against the `filings` table. Three could not:
**B3, B6 and B7 carry no `expected_tickers`** because they ask about all ten companies, so
their accessions come from the facts each question actually reads - `operating_income` for
B3, `revenue` across both years for B6, `net_income` for B7.

**B6 has eighteen accessions, not twenty.** Palantir listed in September 2020 and has no
2017 filing (O-1), so "which company grew revenue fastest between 2017 and 2018" ranks
nine companies while reading as though it ranks ten. A system that answers "of the ten
companies" there is wrong about the corpus, and the gold answer should say nine.

The eleven unsupported rows are marked `-`, but they are **not one kind of unsupported**:
C2, C3, C4, C10 and C11 name something absent from the corpus, while C1, C5, C6, C7 and C8
name a company-year whose filing exists and simply does not report the metric. If
`expected_filings` means "where should the system have looked", the second group wants its
accession and becomes a much better test - the system has to find the right document and
still decline. Undecided.

### I-33 - The 30/30 provenance result is circular, and must not be reported as retrieval

Feeding the workbook's own params straight into `quant()` - bypassing the router - and
comparing the cited `subject` accessions against `expected_filings` gives 30/30 exact over
the answerable quant rows, 117 of 117 accessions.

It is weaker than it looks. `expected_filings` came from `label_helper.py` resolving ticker
and calendar year against the `filings` table; `quant()` resolves the same keys against
`financial_facts`. Two code paths reading one database by the same keys agreed, which they
would absent a bug. It would still have caught a fiscal-vs-calendar off-by-one, a bad
ticker split on the multi-company rows, or the view branch disagreeing with the fact
branch - B5's 20 and B6's 18 resolving exactly is real evidence the plumbing handles the
awkward shapes. But **no retrieval happened**: the quantitative route is SQL and never
touches Chroma, and the router was bypassed on purpose so a failure would be provenance
and nothing else.

One finding to carry into the harness: 117 subject accessions but **125 cited in total**.
The extra eight are `source` and `entered` citations on restated figures - additional
provenance, not errors. A scorer comparing *all* cited accessions against `expected_filings`
would mark those rows wrong. Score on the `subject` role.

Real retrieval accuracy needs the qualitative and hybrid sheets, which need their own
`expected_filings` and a working index (O-17).

### O-25 - A missing upstream file fails as a pandas traceback, not a message

No stage checks that its inputs exist. Clearing Drive and running `load_sql.py` gives
twenty lines of pandas internals ending in
`FileNotFoundError: '/content/drive/MyDrive/capstone/data/filings_10k_10yr.csv'`, with
nothing to say that `ingestion_pipeline.py` is what makes it. The dependency table is now
in `README.md`, but a check at the top of each stage - input missing, name the stage that
produces it, exit - is about ten lines across the six scripts and would turn every one of
these into a one-line answer. Not done.

### I-34 - The vector index that reported 6,986 and held about 840

Written up on 2026-10-29 from the code comments in `path_a_embed.py`, which were citing
"NOTES I-25" for an entry that did not exist - I-25 is the chunking finding. The incident
is the reason `verify_index()` exists, so it belongs in the log rather than only in a
docstring. Anything still pointing at I-25 for this means **I-34**.

On 2026-10-12 a build reported success. `collection.count()` returned 6,986, matching the
chunk count exactly, so every check passed. The HNSW index actually held about **840**
vectors. Retrieval searched roughly 12% of the corpus, silently, for two weeks - returning
plausible passages the whole time, because a vector search over a twelfth of the corpus
still returns its nearest neighbours.

Two things caused it, and the second is why the first went unnoticed:

**`count()` reads the metadata segment, not the index.** Chroma records a row in SQLite as
it goes and holds the HNSW index in memory, writing it on a sync threshold or a clean
shutdown. The row count is therefore complete long before the vectors are, and no count can
detect the gap.

**The store was copied while live.** `path_a_embed.py` builds under `/content` and copies
to Drive (I-15). Copying before `chroma.close()` captures complete metadata beside a
near-empty vector index - and `count()` on the copy reads that complete metadata, so the
copy looks finished too.

The fix is two checks that only a real index can pass: embed a stored chunk and ask whether
it comes back as its own nearest neighbour, and run a metadata-filtered query at all. Both
are in `verify_index()`, which runs on the source and then again on the **copy**, because
the source passing proves nothing about the copy. `close()` now happens before the copy.

The operational rule that follows: **never resume onto a suspect collection.** Resuming
trusts the same row count that is already wrong, so a half-built index stays half-built and
keeps reporting success. Delete `data/chroma` and rebuild. `data/chroma.broken-20261025`
and `data/chroma.partial-killed` are the quarantined remains, 204 MB and git-ignored;
they can go once nobody wants the forensics.

### I-35 - A cacheless rebuild reproduced every figure, and exactly one column drifted

On 2026-10-29 the Drive copy was cleared completely - every derived file **and** all three
SEC caches - and the pipeline re-run from scratch in Colab, re-downloading 96 filings, 51
XBRL instances and 11 company fact sets. The result is the strongest reproducibility
evidence the project has:

| | |
|---|---|
| rows | 1,680, unchanged |
| columns | 27, unchanged |
| cells different | **35**, every one of them `sec_frame` |

Every value, every provenance field - `value`, `value_as_reported`, `restated`, `derived`,
`split_factor`, `source_accn`, `restated_in`, `component_accns`, `concept_used`,
`tag_conflict` - came back identical from a fresh download. So did
`filings_10k_10yr.csv`, `sections_index.csv` and `chunks_summary.csv`, which the Colab
push did not even include because they were byte-for-byte the same. The pinning works:
`START_YEAR`/`END_YEAR` and `AS_OF_DATE = 2026-09-21` make the corpus independent of when
you run it.

**`sec_frame` is the exception, and cannot be pinned.** It is SEC's own calendar-frame
label (`CY2024`, `CY2026Q2I`) attached to facts in `companyfacts`, assigned and revised on
SEC's schedule rather than the filing's. 35 facts that carried a frame in the September
download have none in the October one - the drift is only ever in that direction here, and
it touches all ten companies. `AS_OF_DATE` filters facts by *filing* date and has no
purchase on an annotation SEC edits afterwards.

Nothing reads the column: `path_b_financials.py` writes it, `load_sql.py` gives it a column
in the schema, and no query, view or script consults it. The drift is therefore cosmetic -
but any future rebuild will show it as a diff, and it is worth knowing that is expected
rather than a regression. If a clean diff ever matters more than the annotation, dropping
`sec_frame` would make rebuilds bit-identical.

*Method note.* A first attempt to compare the two versions with a pandas merge reported
differences in six columns including 1,554 rows of `component_accns` - all artefacts of
comparing missing values after `astype(str)`. `git diff` said 35 lines, which was correct.
Comparing two CSVs cell by cell against the raw rows took five lines and no judgement; the
dataframe comparison took longer and was wrong. Prefer the dumb comparison.

### I-36 - The index check failed a healthy index, because it queried with the wrong vector

The 2026-10-29 rebuild ended with `verify_index()` refusing the store:

```
self-retrieval : 10/12 chunks found themselves
*** THE STORE IS NOT USABLE ***
```

That is almost certainly a false alarm, and the test had two defects that compound.

**It queried with a vector that was never indexed.** Chunks are embedded whole -
`vectors = embed(batch["text"].tolist(), TASK_DOC)` - and target 380 words, median 388,
which is roughly 2,200 characters. The check embedded `doc[:1200]`: a prefix covering
about half a median chunk. The resulting vector is not the chunk's vector, so "did the
chunk come back" was really asking "is this chunk's first half still nearest to its own
whole". For a chunk whose second half carries different content, it need not be.

**It looked only three deep.** O-15 is that near-duplicate chunks crowd out the top-k -
risk-factor boilerplate repeats almost verbatim across up to ten filings per company. A
chunk's three nearest neighbours can easily be the same paragraph from adjacent years,
leaving the chunk itself at rank four.

Fixed: embed the whole chunk, look `SELF_RETRIEVAL_K = 20` deep, sample 40 instead of 12,
and report the worst rank so a borderline result is readable rather than binary.

**The threshold stays at 90%, deliberately.** The temptation after a red result is to
loosen until it goes green, which is how the original incident would have been missed. The
justification here is different: the test measured the wrong thing. It also keeps its
teeth - an index holding 840 of 6,986 vectors fails this at roughly 1/12, nowhere near
10/12, so the 2026-10-12 failure would still be caught loudly.

What this does **not** establish is that the index is complete; only that the evidence for
calling it broken was unsound. Re-running the fixed check is what settles it. If
self-retrieval is still short of 90% with the whole chunk and twenty neighbours, the store
really is incomplete and should be deleted and rebuilt - never resumed (I-34).

### I-37 - `is_bf16_supported()` says yes on a T4, and that is how the GPU ran out of memory

The first end-to-end run on Colab answered four questions and then died:

```
torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 3.11 GiB.
GPU 0 has a total capacity of 14.56 GiB of which 1.90 GiB is free.
```

A 3.11 GiB allocation inside `scaled_dot_product_attention` is a **materialised attention
matrix**, and no modern kernel makes one - flash and memory-efficient SDPA stream it in
tiles. The arithmetic names the prompt exactly: 3.11 GiB / 2 bytes / 32 query heads = 52M
elements per head, and the square root of that is ~7,220 tokens.

The chain, from the bottom:

1. On sm_75 (T4) PyTorch has **no** flash kernel and no memory-efficient kernel for
   **bfloat16**, so SDPA falls back to the maths implementation, which builds the whole
   B x H x S x S tensor.
2. The model was in bfloat16 because the I-30 guard did not fire.
3. The guard did not fire because **`torch.cuda.is_bf16_supported()` returns True on a
   T4** - it counts EMULATED bfloat16 as supported.

So the predicate was the bug. It now asks the hardware directly:

```python
if torch.cuda.is_available() and torch.cuda.get_device_capability()[0] < 8:
    _dtype = torch.float16
```

bfloat16 is native from sm_80 (A100) and sm_89 (L4) onward, emulated below. In float16 the
memory-efficient kernel is available on sm_75, the 3.1 GB line disappears, and the budget
goes from 13.3 GB to about 10 GB on a 14.56 GB card.

Two things worth keeping straight. The guard, as written in I-30, was a **no-op** - before
it the line read `dtype="auto"` and with it the value stayed `"auto"`, so it changed
nothing and caused nothing. And the reason this never appeared before is that it could
not: there was no vector index until 2026-10-29, so `qa_pipeline.py` had never started.
Questions 1-3 are quantitative and carry no passages; question 4 retrieved two; question 5
was the first **hybrid** one ever to reach synthesis, and the first prompt long enough to
matter. The failure was waiting for the first long prompt, not for any change.

### I-38 - The per-filing cap starves a narrowed query, and the knobs are now environment variables

Question 4 of that run - "Why did Micron's gross margin fall in 2023?" - retrieved **2 of
19 candidates, every one of them from the same filing**, and the trace shows seventeen
dropped as "per-filing cap". The router had already narrowed to MU and 2023, so there was
only one filing to draw from; the cap then threw away the rest and left four of the six
`TOP_K` slots empty. The answer was written from two passages where six were available.

That is the opposite of what O-15 wanted. The cap exists for a broad question, where one
company's near-identical risk factors would otherwise fill every slot. Once a metadata
filter has reduced the pool to a single document, there is no diversity left to protect
and the cap only shortens the context.

`MAX_PER_FILING` now defaults to **0, meaning no cap** (user's decision, 2026-10-29). The
mechanism stays, so O-15's protection is one environment variable away if a broad question
turns out to need it.

While there: `TOP_K`, `RETRIEVE_K`, `MAX_PER_FILING` and `PASSAGE_CHARS` all read from the
environment, which makes them sweepable without editing code and gives a direct lever on
prompt length if memory is tight. And `retrieve()` no longer takes `k=TOP_K` as a default
argument - Python evaluates that once at import, so reassigning `qa.TOP_K` in a notebook
changed the module attribute and nothing else, failing silently. It reads `TOP_K` at call
time now.

Note that these two changes push in opposite directions on memory: removing the cap makes
a narrowed query use all six slots instead of two, which lengthens the prompt, while
float16 removes the materialised attention matrix. The float16 saving is much the larger.

### I-39 - The router calls 2025 unsupported, because the model does not believe it exists

First full run of the seven demo questions, 2026-10-29. "How much did AMD's revenue
increase between **2020 and 2025**?" came back:

```json
{"route": "unsupported", "confidence": 0.0,
 "reasoning": "Revenue data for AMD between 2020 and 2025 is not available in the
  stored metrics."}
```

It is available. AMD has all ten calendar years, 2025 revenue is $34,639,000,000, taken
from the FY2025 10-K `0000002488-26-000018` filed 2026-02-04, with no nulls and no
restatement. The row is as clean as any in the table. The same question routed
`quantitative` / `change` / confidence 0.95 on the previous run.

The cause is not the data and not the retrieval: **the corpus extends past the model's
knowledge horizon.** Qwen3-4B-Instruct-2507 was trained before the FY2025 filings existed,
so when a question names 2025 explicitly its prior - annual data for that year cannot be
out yet - overrides the system prompt that lists 2016-2025 as held. The prompt stated the
range but never said the range was authoritative, so the model treated it as a claim to be
checked against what it knows.

A second probe made it unambiguous. Asked the bare question "AMD Revenue in 2025?":

```
ROUTE unsupported | confidence 0.95
why: 2025 is outside the available data range of 2016-2025 for AMD
```

The stated reason **contradicts itself in its own sentence**: 2025 is the endpoint of
2016-2025. The model is not evaluating the range at all. It pattern-matches "2025 is too
recent to exist", decides unsupported, and then writes a justification that quotes the very
range it is violating. And this time **confidence was 0.95**, where the first instance
reported 0.0.

That kills confidence as a signal. Across one run it reported 0.0 on a wrong abstention,
0.0 on two correct ones, and 0.95 on another wrong one. It tracks nothing about
correctness, and no scorer should weight it.

Note which questions it hits. Q1 (NVIDIA 2024) and Q3 (Micron 2022-2024) were fine. Q5
(Oracle, no years given) had the router fill 2016-2025 itself and did **not** route
unsupported. It is the year written *in the question text* that triggers it.

**Correction, same day.** I first attributed this to the router prompt. That was wrong,
and the user caught it: the prompt was byte-identical between the run where this question
routed correctly and the run where it did not - only the dtype changed (I-37). The prompt
rule below is harmless and may help, but the cause is float16 degrading the model's
reasoning, and I-41 records a second failure of the same kind on a *metric* rather than a
year, which no amount of year wording would have touched.

Added to the router prompt anyway, making the range a fact rather than a claim:

> The year range above is a FACT about this database, not a prediction. Every year in it
> is present, including the most recent one, whose 10-Ks were filed the following year.
> Judge a year by that range alone - never by whether you expect the data to exist yet.

Worth keeping as an evaluation finding in its own right. A false "unsupported" on an
answerable question is the most damaging error this system makes, and it cannot be caught
by confidence: this one reported **0.0**, exactly like the two *correct* abstentions in the
same run (Tesla, and a 2027 forecast). Any scorer keyed on confidence will grade all three
alike. The distinction has to come from the label, not the model.

It also sets a standing trap for the corpus: every year the window advances, the newest
year is one the model has never seen, and this reappears unless the prompt keeps saying so.

### I-40 - The query encoder was holding 1.3 GB to embed one sentence

`qa_pipeline.py` loaded BGE-large onto the GPU, used it once per question -
`encoder.encode([QUERY_PREFIX + question])`, a single short string - and then left it
resident for the whole run, holding about 1.3 GB that the local model needed for
attention. On the CPU that call costs tens of milliseconds and returns the same vectors.

It now goes to the CPU by default whenever a local LLM shares the card, overridable with
`CAPSTONE_EMBED_DEVICE`. On a T4 that takes the worst observed case from 13.31 GB to
12.01 GB of 14.56, which is the difference between the OOM in I-37 and fitting. It does
not touch `path_a_embed.py`, which has its own encoder and genuinely needs the GPU for
6,986 chunks.

`PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` is also set before torch is imported,
as the OOM message itself suggests: it lets the allocator grow a segment instead of
needing one contiguous 3 GB block beside 8 GB of weights.

`CAPSTONE_DTYPE` now overrides the dtype choice, because after I-37 the sm_75 default is
float16 and I-39 showed that is the wrong trade for reasoning quality. On a T4 the right
configuration is bfloat16 with a shorter prompt; the guard's automatic answer is only a
default.

### I-41 - The router declines questions whose parameters it has just validated

Two instances, one week apart in shape but identical in kind:

```
Q: How much did AMD's revenue increase between 2020 and 2025?
   unsupported | "Revenue data for AMD between 2020 and 2025 is not available"

Q: AMD Liabilities in 2016?
   unsupported | "Liabilities is not a stored or computed metric in the system."
```

`liabilities` is in the router's own prompt - the last of the eighteen stored metrics -
and the model **extracted it correctly** as `metric=liabilities` before declaring it does
not exist. AMD liabilities 2016 is in the table at 2,844,000,000. The first case is the
same move against the year range, quoting "2016-2025" while calling 2025 outside it.

I-39 attributed that first case to the router prompt and added a rule saying the year range
is a fact. **That attribution was wrong** - the prompt was byte-identical between the run
where the AMD question routed correctly and the run where it did not; only the dtype
changed. The prompt rule is harmless and may help, but it was not the cause, and a second
failure on a *metric* rather than a year shows the problem is not about years at all. What
these share is a model asserting the negation of a list it was given in the same prompt.

Prompt wording cannot be relied on to fix that. The closed-set validation already in
`route()` asks whether the FIELDS are legal; this adds a check on whether the ROUTE is
consistent with them. It overrides "unsupported" only when the model's stated grounds are
demonstrably false, and it is deliberately narrow - it requires

- a **named, valid company**, so an out-of-corpus one is never rescued, whether its ticker
  was dropped by validation or never named at all;
- a **real metric**, so "stock price" still declines;
- **years inside the window**, so a forecast or a pre-2016 year still declines.

`route_raw` keeps the model's own answer beside the corrected one, so router accuracy stays
measurable before the correction as well as after - the evaluation should report both.
`CAPSTONE_ROUTE_GUARD=0` turns it off entirely.

Nine cases checked by feeding canned router JSON through `route()` with no LLM involved:
the two real failures and a wrongly-declined narrative question are corrected; Tesla with
no ticker, Tesla with an unheld ticker, a 2027 forecast, a stock-price metric, a 2015 year
and a question naming no company are all left declining. With the guard off, zero
overrides.

What it does not do is make the router right. A false "unsupported" on an answerable
question is still the most damaging error this system makes, and the guard only catches the
subset where the model contradicts its own extraction. One that declines *and* extracts
nothing is indistinguishable from a correct refusal, and confidence does not separate them
either (I-39).

### I-42 - A flag and the object it controls were set together, so one could not be changed

Turning the reranker on inside a notebook holding this code as cells gave:

```
AttributeError: 'NoneType' object has no attribute 'predict'
```

`USE_RERANKER` and `reranker` were both set at import:

```python
reranker = None
if USE_RERANKER:
    reranker = CrossEncoder(RERANK_MODEL)
```

so setting `USE_RERANKER = True` afterwards left `reranker` at None, and `retrieve()` -
which reads both as globals at call time - went straight into `None.predict`. The flag
said yes and the object did not exist.

The reranker now loads on first use through `get_reranker()`, and `retrieve()` calls that
rather than the global. The flag alone is sufficient, whenever it is set, and the 1.1 GB of
weights is still never fetched for a run that does not rerank.

The general shape is worth remembering: a flag and the thing it switches on must not be
two separate pieces of state that can disagree. Either derive the behaviour from the object
(`if reranker is not None`) or make the flag able to produce it, which is what this does.
Reading the configuration at call time - which `TOP_K`, `MAX_PER_FILING` and the rest now
do - is only half the job if the expensive object behind it was still built once at import.

### I-43 - An exactly-matched closed set turned a sloppy reply into the wrong question

The closed-set validation matched the router's output against `TICKERS` and `METRICS`
exactly and case-sensitively, which made two failures possible, both silent.

**The ticker one is the worse of the two.** A value the model wrote in lower case, or as a
company name, was dropped:

```python
r["tickers"] = [t for t in (r["tickers"] or []) if t in TICKERS]
```

and `quant()` reads an empty list as *every* company:

```python
tickers = params["tickers"] or TICKERS
```

So `"tickers": ["nvda"]` for "What was NVIDIA's revenue in 2024?" would have returned
revenue for all ten companies, with the model then writing a confident answer over them.
No error, no warning, and the trace would only show it to someone comparing the parsed
JSON against the validated params line by line.

The metric one is louder but still unhelpful: `"Revenue"` or `"gross margin"` became None,
and the question died as "no metric identified" rather than saying what it had failed to
recognise.

Case and separators are noise, so they are normalised now - tickers by upper case, metrics
by lower case with spaces, hyphens and underscores removed. A dropped value is also traced,
with the consequence spelled out when an empty ticker list is about to become all ten.

**Not fuzzy matching, deliberately.** "Is this metric held?" is a question the router has to
be able to answer *no* to: X-series questions depend on "price per bit" and "stock price"
staying unmatched, and a close-enough match would quietly turn an unsupported question into
a wrong answer. Normalising noise is not the same as guessing intent.

Eight cases checked through `route()` with canned replies: `nvda` recovers to `NVDA`,
`Revenue` and `gross margin` and `gross-margin` all resolve, while `Nvidia`, `TSLA`,
`price per bit` and `stock_price` stay unmatched.

The question that prompted this - "if I misspell a metric, will the router not pick it
up?" - has a different answer for the two directions. A typo in the *question* is handled
by the model reading natural language, and almost never reaches validation. A typo in the
model's *JSON* is what this guards, and it was previously fatal or, worse, silent.

### O-26 - "Fiscal year 2023" is read as calendar 2023, so the question is answered about a different year

Two phrasings, one answer:

```
Q: What was Microsoft's Net Income in 2023
   quantitative | years=2023-2023 | $88,136,000,000

Q: What was Microsofts Net Income in Fiscal year 2023
   quantitative | years=2023-2023 | $88,136,000,000
```

The second is wrong. Microsoft's **fiscal 2023** is calendar 2022 and $72,361,000,000
(`0000950170-23-035122`); what came back is calendar 2023, fiscal **2024**,
`0000950170-24-087843`. A $15.8bn error, and the word "Fiscal" changed nothing in the
router's output - the two questions produced identical params.

The rule is in the prompt and is being ignored:

> Years are CALENDAR years. A fiscal year mentioned in the question maps to the calendar
> year holding most of it.

It only matters for the three companies whose fiscal year is offset: NVDA, MSFT and ORCL
are all -1, consistently across ten years. For the other seven the two readings coincide
and the question never arises.

What makes it worse than a silent wrong answer is that the synthesis **says** what it did:
"the net income for calendar year 2023, corresponding to fiscal year 2024". The system
states it is answering about fiscal 2024 to someone who asked about fiscal 2023, and
reports confidence 1.0 doing it.

Not fixed. The same shape as I-41 - a rule stated in the prompt that the model does not
apply - so prompt wording alone is unlikely to settle it. The deterministic option is to
detect "fiscal" in the question and shift the year by the company's known offset before
the SQL runs, which is a closed-set correction like the route guard rather than a request
to the model.

### O-27 - The model does arithmetic it was told not to do, and gets it wrong

Asked for the average net margin across the ten companies in 2022, it answered:

> (5.6% + (-0.5%) + 34.6% + 21.2% + 19.9% + 34.1% + 28.2% + 16.2% + 17.0% + (-19.6%))
> / 10 = **18.34%** [N1]...[N10]

Every one of those ten figures is correct and correctly cited. The sum is 156.7, so the
mean is **15.67%** - matching `v_ratios` exactly, and matching the 0.1568 computed for B7
in `reports/label_quant_blanks.md`. The model overstated it by **2.67 percentage points**
while showing its working.

Two failures stacked. The router chose `computation=value` rather than `average`, so the
COMPUTED line listed ten margins instead of their mean and left a gap for the model to
fill. And the model filled it, despite the synthesis prompt saying:

> Quote figures exactly as given; do not recompute, re-scale or re-round them.

**The important consequence is for the evaluation, not the answer.** Every figure the
answer cites is right; the wrong number - 18.34% - is the one with no citation, because it
was never in the evidence. So a numeric-citation check of the kind D-44 and O-24 describe
passes this answer completely. "Every figure is cited and every citation resolves" is not
the same as "every number is correct", and an evaluation that only checks citations would
score this as clean.

This is also the strongest argument yet for the design choice behind D-10: arithmetic
belongs in pandas, where it is auditable and identical for every question of that type.
The pipeline already has an `average` computation that produces 15.67%. The failure is
that the router did not ask for it and nothing stopped the model from improvising.

Not fixed. Two directions, and they are independent: make the router choose `average` for
a question that asks for one, and have synthesis refuse any number that does not appear in
the evidence block - which is checkable in code, since the numbers are all there with
their keys.

### D-53 - `v_growth` deleted; the concept-change warning moves into the flags

`v_growth` precomputed year-on-year change. Nothing read it. `quant()` reads
`financial_facts` and `v_ratios`, and growth reaches it as a **computation** the router
names - change, percent_change, average, trend - applied in pandas over whatever rows the
query returned. The only consumer grep found was a `growth_series()` helper in
`load_sql.py` that nothing called.

Keeping it was worse than redundant. Its join is
`prev.calendar_year = cur.calendar_year - 1`, so it is year-on-year only and cannot
express A6, B8 or X3, which span 2020-2025 and 2022-2025. It covers fact metrics only, so
a question about gross margin over time could never use it. And `change_pct` held a
**fraction** (1.6238 for Oracle's +162% capex) while its name says percent - read raw,
that is a 100x error waiting to be made, and the only reason an Excel view of it looked
right was that Excel's % format applied the missing multiplication by accident.

A note on where arithmetic belongs, since deleting a view looks like moving computation
out of SQL. It is not. The guarantee is that **the LLM** cannot invent a column, a filter
or an arithmetic step, and that is unchanged: the router returns one string from
`COMPUTATIONS`, validated against the closed set, and `quant()` then runs a hardcoded
`if/elif`. The model never calls a tool, never writes SQL, and never sees the numbers at
that point. Whether the deterministic step executes in SQLite or in pandas is immaterial
to that guarantee - and pandas handles any span and any metric source with one code path,
where SQL would need a template per computation per source.

**What the view did carry, and the pandas path dropped, is `same_concept`.** That matters:
six of the nine companies with both 2017 and 2018 revenue changed XBRL concept at the ASC
606 transition, Micron - the fastest grower at +49.55% - among them. B6's answer is a
growth rate computed across a tag switch, which is the trap it sets and which X10 tests,
and the system had no way to say so.

So the warning is now a flag in `quant()`, raised for `change`, `percent_change` and
`trend` when a ticker's rows do not share one `concept_used`:

```
(MU changed XBRL concept inside this span (SalesRevenueNet -> Revenues), so the two
 ends are not strictly like for like)
```

It needs no query - `concept_used` is already on every fetched row. Checked on five cases:
B6's span raises six flags, MU alone raises one naming both concepts, AMD and ORCL raise
none, and a plain `value` lookup stays quiet.

### I-44 - A "-" placeholder in gold_quote became a one-character retrieval target

The sheet uses `-` to mean "deliberately no value", the convention `expected_filings`
already follows. Twenty unsupported hybrid rows carry it in `gold_quote` too. `cmd_check`
skipped only blank and "nan", so it searched for a literal hyphen - and found one, in
fourteen of the twenty filings:

```
H53  found  000000248825000012_mda.txt  378 -> 379   mda_0000
H54  found  000101872424000008_mda.txt  102 -> 103   mda_0000
```

A **one-character span**, converted into chunk-level gold like any other. Fourteen rows
acquired a false retrieval target pointing at whichever chunk happened to contain an early
hyphen - usually `mda_0000`, the first chunk of the filing, because punctuation is dense in
the header. Any retrieval score computed against those rows would have been measuring
whether the system returns the top of the document.

Only six reported NOT FOUND, so the failure was 70% silent, and the six that failed were
the ones that looked like the problem.

Two guards, because the two causes are different. `-`, `--`, `n/a` and `none` are now
recognised as the no-quote marker and recorded as `no quote needed` rather than searched;
that keeps the distinction worth having, where **blank means not yet labelled** and `-`
means **labelled as needing none**. And any quote under `MIN_QUOTE_CHARS` (25) is rejected
as `TOO SHORT` rather than matched, since a real passage is a sentence or more and anything
shorter will land on an arbitrary character.

After the fix: 20 rows "no quote needed", 3 found spans of 153 to 523 characters, no
one-character matches.

The shape is one this project keeps producing - a marker read as data. `restated = False`
meaning both "equal" and "could not compare" (I-26); an empty ticker list meaning "all ten"
(I-43); `NaN` being truthy so a derived row emitted a citation reading "nan" (D-48). Worth
stating once in the write-up rather than three times: every sentinel needs a type that
cannot be confused with a value, and the check that reads it has to know which it is.

### I-45 - Our retry ladder ignored the wait the server was asking for

The first Gemini embedding run died after 50 of 6,986 chunks:

```
[retry 5/5] ClientError: 429 RESOURCE_EXHAUSTED ... waiting 16s
RuntimeError: embedding failed after retries - re-run to resume
```

The error text said what to do. In full:

```
Quota exceeded for metric: embed_content_free_tier_requests, limit: 100,
model: gemini-embedding-1.0 ... Please retry in 58.914309381s.
```

`embed()` backed off on a ladder of its own - 1, 2, 4, 8, 16 seconds - and gave up after
31 seconds of waiting against a server asking for 59. Every one of the five attempts was
guaranteed to fail before the first one was made. The ladder was not too short; it was
answering a question the server had already answered.

Fixed: `_server_wait()` reads `Please retry in Xs` or a `retryDelay` out of the error and
sleeps that, +2s of margin, capped at `MAX_SERVER_WAIT` (90s, `CAPSTONE_MAX_SERVER_WAIT`).
Above the cap it returns `None` and the run fails, which is correct - a delay that long is
the daily cap, not congestion, and a process that sleeps through the night looking alive
is worse than one that stops. Transient errors with no figure keep the exponential ladder.

**Which limit actually bit.** Measured against the live API, not assumed:

| Free-tier cap | Our load | |
|---|---|---|
| 100 requests/min | 140 requests total (`BATCH_SIZE = 50`) | fine |
| 1,000 requests/day | 140 | fine |
| **30,000 tokens/min** | **one batch of 50 chunks is ~32,000 tokens** | **over, on its own** |

The corpus is 6,986 chunks / 18.05M characters, about 4.5M tokens. A single batch could
not fit inside a free-tier minute, so the run was never going to finish regardless of the
retry logic - the ladder only decided how fast it discovered that. Resolved by enabling
billing (~$0.68 at $0.15/1M input tokens; Tier 1 lifts the caps to ~3,000 RPM / 1M TPM).

Worth stating in the write-up next to I-26 and I-44: the same failure as a marker read as
data, one level up. The API returned a *correction*, and we read only the *status*.

### I-46 - Three ways `label_helper check` rejected quotes that were correct

Hand-labelling stalled because `check` reported failures on passages that had been copied
accurately. The search is a whitespace-normalised exact find, which was right in principle
and wrong about what "the same text" means.

**Typographic characters.** `normalise` folded case and collapsed whitespace, and nothing
else. 10-K text is full of characters that a paste, an autocorrect or a different source
renders differently, and every one of them broke a match:

```
right single quote  ->  '      BREAKS
left/right double   ->  "      BREAKS
em dash / en dash   ->  -      BREAKS
bullet              ->  *      BREAKS
```

Forty section files alone hold 1,573 bullets, 820 right single quotes, 653 curly doubles
and 578 dashes, so this was not an edge case. `FOLD` now maps them to ASCII on BOTH sides.
Every entry is one character for one character, deliberately: the span is recovered through
`index`, which pairs each kept character with its position in the raw text, so a fold that
changed length would silently shift `char_start`/`char_end`. Multi-character expansions do
not belong in that map.

**A space before punctuation.** `strip_tags` leaves the section text reading
`"Cash flows from operating activities : "` where the filing renders `"activities:"`,
because the colon sat in its own HTML element. Collapsing runs of whitespace does not
reconcile those - one space is not no space - so a correctly copied heading was NOT FOUND.
`TIGHTEN` drops whitespace before `:;,.!?%)]}`. This one is a DELETION, not a substitution,
which is why it is safe: `out` and `index` are appended in lockstep, so removing from both
keeps every remaining character paired with its true position. Verified on an 86,129
character section - lengths equal, recovered span byte-exact. It also fixes `"30 %"`.

**Unsupported rows were searched at all.** The `-` placeholder of I-44 was replaced by a
written reason - "company out of scope", "Metric Absent for Company" - which `check` then
treated as a quote and flagged TOO SHORT. But `expected_route` is `unsupported` on those
rows, meaning there is no passage to find by definition. `check` now reads the route column
as the authority and records the cell as the reason without searching it. The reason is
better than the `-` it replaced, because it says *why* and that goes into the write-up.

Two smaller ones alongside: `check` only warned about Excel's `~$` lock in `fill`, which
writes, so `check` silently read the last SAVED workbook and labelling that had not been
saved looked rejected rather than unseen; and "no quote needed" was printed under a
"NOT FOUND - fix these" heading, so five correct rows read as failures.

After the fixes: 39 questions labelled, 9 with gold passages (17 spans, 13 distinct
chunks), 30 marked as needing none, and nothing unresolved. All previously found spans
re-ran byte-identical, which is the check that mattered - a normalisation change that moved
an existing span would have corrupted gold already in use.

The shape is I-44's, three more times. A marker read as data, an absence read as a failure,
and a stale read reported as a rejection.

### O-28 - `expected_value` holds five different kinds of thing, and only one is a figure

Found while composing answer text from the column, which is no longer done (that work was
dropped as unnecessary once answer correctness became a hand-marked 1/0 column). The
findings are about the **sheet**, not about that mechanism, so they outlive it - and they
matter directly when marking `answer_correct`, because on these rows `expected_value` is
not the thing to compare an answer against.

Of 63 rows with a non-empty `expected_value`:

| shape | rows | what the cell holds | what the answer actually has to say |
|---|---|---|---|
| plain scalar | 36 | a number in `expected_unit` | the figure |
| non-numeric | 23 | per-company text, e.g. `AMZN 55021000000` | a comparison across companies |
| `trend` | 5 | a whole series, `2020=9.76e+09; 2021=...` | the *shape* of the series |
| `value` + `tickers=ALL` | B3 and kin | the winning figure only | **a company name, which is nowhere in the row** |
| `change` on a `ratio` | X1, H3 | a fraction | percentage **points**, not percent |

Three consequences worth holding on to:

**B3 cannot be graded against `expected_value` at all.** *"Which of the ten companies had
the highest operating margin in 2024?"* stores `0.6241`. A system that answers "62.4%"
without naming the company has not answered the question, and a system that names the wrong
company while quoting the right figure would match the cell exactly. The label is a check
on the figure, not on the answer.

**A change in a ratio is in percentage points.** `X1` stores `0.4216` for a move in MU's
operating margin. "Rose 42.2%" and "rose 42.2 percentage points" are different claims and
only the second is true. Marking an answer that says the first as correct would bake the
error into the results.

**H22 should be re-labelled or retired before it is marked.** It asks for the percent change
in MU gross margin from 2022 to 2023, over a series that crosses zero, giving -120.2%.
Arithmetically correct, nearly meaningless as prose, and unfair to score an answer against.
Same family as the open point on the unweighted arithmetic mean: the computation is defined,
and defined wrongly for this data.

### O-29 - The data-caveat rows abstain on the half that is the test, in three different ways

Ran X4-X10 - the seven hand-written `HYBRID` rows that ask about a quirk of the data rather
than about a company - through `qa_pipeline` on the Gemini backend. Trace:
`reports/trace_xrows_20261116_1802.jsonl`. One passed, one half-passed, five abstained on
the caveat with some form of *"the provided evidence does not contain."*

| row | question about | route taken | outcome |
|---|---|---|---|
| X4 | META cost discipline vs margin trend | quantitative | trend right, claim half unanswered |
| X5 | AMD share gains vs revenue growth | hybrid | **pass** - 14% growth and the segment drivers |
| X6 | MSFT 2016 filing vs database value | qualitative | abstained |
| X7 | AMD 2017 revenue across filings | hybrid | both figures found, difference unexplained |
| X8 | ORCL has no total cost of revenue | qualitative | abstained |
| X9 | AMZN gross margin not peer-comparable | qualitative | cost of sales listed, comparability not |
| X10 | AVGO net income changes basis in 2019 | hybrid | abstained |

The caveat these questions ask about is **not in the filings**. It is in our own metadata -
`METRIC_NOTES`, `restated`, `derived`, `concept_used` - and the path for it already exists:
`quant()` builds `flags` and `notes` and line 825 appends both to the numbers block that
goes to synthesis. So this is not a weak model. It is three separate places where that
metadata never arrives, and they need different fixes.

**Routing to `qualitative` skips `quant()`, so the note is never fetched.** X8 and X9 both
went qualitative - X9 with `metric=None`. Each has a `METRIC_NOTES` entry that is close to a
verbatim answer: ORCL `cost_of_revenue` is *"sum of Oracle's cloud/license-support, hardware
and services expense lines (company-specific tags) - Oracle reports no total"*, AMZN
`gross_profit` is *"derived; Amazon's cost of sales excludes fulfillment and technology
costs, so this is not comparable to peers"*. Neither was ever read. Retrieval went to the
MD&A instead and returned Oracle's segment *"Total Margin %"* discussion, a different
concept. A question naming a metric should reach the fact table even when it reads as prose.

**A single-year span cannot trigger the series flag.** X10 routed `computation=trend` with
`years=2019-2019`, so SQL returned one row. The concept-change flag fires only when more
than one distinct `concept_used` appears *inside the span*, so with no span the
`NetIncomeLoss -> ProfitLoss` switch the row exists to catch was structurally invisible.
This one is probably just the year range: widen it and D-53's flag fires on its own.

**The flag fires and says too little.** X7 is the near-miss and the most useful of the
seven. The quantitative path worked exactly as designed - `subject` $5,329M from the 2018
filing, `source` $5,253M from the 2020 filing, and *"some values were restated after their
original filing"* reached the prompt. The answer named both figures and the restatement,
then said it could not account for the difference. The flag says **that** a value was
restated, never **what** changed, and no 10-K narrates a restatement relative to our
database, so retrieval cannot close the gap. X6 is the same shape. Either the flag carries
the as-filed/current pair and the two accessions as its explanation, or these rows are
asking for something the corpus genuinely does not hold and should say so deliberately
rather than by abstention.

X4 is a milder fourth case: it routed `quantitative`, so nothing was retrieved. The margin
trend is right (24.8 -> 34.7 -> 42.2 -> 41.4) but the *"says it is disciplined on costs"*
half needed the MD&A, and the row is labelled `hybrid`.

Not fixed. Note also that router latency was 0.0s on nearly every question, so the routes
came from `data/llm_cache.sqlite` - this reproduces an earlier run's routing rather than
sampling it fresh, and a rerun with the cache cleared may route differently.

### O-30 - The PAIR quadruples label all four members `hybrid`, and the design says otherwise

The comment at `build_eval_set.py:190` describes the quadruple as three questions that
*"must route quantitative with different computations"* plus a fourth causal one that must
route qualitative or hybrid. The loop beneath it passes `H` as the route for all four, so
`What was NVIDIA's revenue in 2024?` carries `expected_route = "hybrid"`.

That is 8 companies x 3 non-causal members = **24 rows** on which a router that correctly
answers `quantitative` is scored wrong. Three of the seven X rows above also routed somewhere
other than their labelled `hybrid`, so router accuracy on the hybrid sheet cannot be read at
face value until this is settled.

Either the comment is stale or the labels are, and it has to be decided before the sheet is
used to report a routing number. The causal twin - member four, the one the structure exists
for - is correctly labelled either way.

### I-47 - The reranker is ~95% of retrieval time, and the candidate count was not the knob it looked like

Instrumented `retrieve()` into three stages, because `timings["retrieve"]` was one number
and "retrieval is slow" was therefore an unanswerable complaint. Measured on the Windows
machine, NVDA FY2024, local bge-large collection, no LLM call involved:

| stage | reranker off | reranker on, 50 candidates |
|---|---|---|
| embed the query | 0.35s | 0.56-0.87s |
| Chroma ANN search | 0.20s | 0.08-2.63s (noisy, effectively free) |
| cross-encoder | - | **11.97s warm, 35-40s on the first call of a cold process** |

Per candidate the cross-encoder costs **~0.25s warm** (5.54s at 10, 6.63s at 20, 11.97s at
50 - the per-item cost falls with batch size, the total still rises). So reranking is not a
tweak to retrieval cost, it *is* the retrieval cost, by roughly twenty to one. The cold-run
figure matters for a demo: the first question anyone asks pays three times what the second
one does, and that is batch warm-up, not model loading - `get_reranker()` measured 0.0s
because the module already loads the encoder at import.

*The separate finding:* `retrieve()` reads `RERANK_CANDIDATES` (D-41, fixed at 50) instead
of `RETRIEVE_K` whenever the reranker is on. That is deliberate in the pipeline and the
eval depends on it, but it meant the dashboard's "Candidates from Chroma" slider did
nothing in exactly the configuration where it governs almost all the latency. The dashboard
now writes both from one slider and prints the estimate (`≈13s per question` at 50); the
pipeline default is untouched, so `scripts/evaluate.py` still reranks 50.

*Also measured:* on the **Gemini** collection the query embedding is a network round trip -
**1.11s before retrieval starts**, every question, against ~0.4s locally for bge-large.
With the reranker off, that single hop is most of the qualitative path's time.

*What this does not say:* nothing here is about answer quality. Whether 50 candidates beat
20 is still a question for the labelled set (D-41, O-19); this only prices the choice.

*Now visible without reading a trace file:* `trace["timings"]` carries
`retrieve.embed_query`, `retrieve.chroma_query`, `retrieve.rerank` and
`retrieve.rerank_load`; `trace["config"]` adds `rerank_candidates`, `query_backend` and
`llm_cache`; the CLI prints a config line under each answer, and the dashboard shows the
same line above every answer plus the per-stage table. The point of putting it above rather
than in a panel: the sidebar says what was *asked for*, the banner says what the pipeline
*reports having used*, and a control that silently fails to bind shows up as a disagreement
between the two (the failure mode I-38 and I-42 both describe).

### O-31 - Passage length is set in one place and consumed by five, and only one of them fits

**Open. The cross-encoder is the part that already measurably hurts.**

`path_a_chunks.py` targets `TARGET_WORDS = 380` with `OVERLAP_WORDS = 60`, which was chosen
against bge's 512-token limit on the assumption that 380 words fit. Measured with the
model's own tokenizer over a 400-chunk sample, they do not:

```
words   mean 393                       (TARGET_WORDS = 380 - the chunker is doing its job)
tokens  mean 546, median 569, max 742  (financial prose tokenises worse than plain English)
over 512: 288/400 = 72%
```

Each chunk also carries a `TICKER fiscal YYYY 10-K | Section |` header - 58 characters, **20
tokens**, identical for every chunk of the same filing. It helps the bi-encoder, which sees
one chunk at a time and benefits from knowing whose filing it is. It is pure cost to the
cross-encoder, which is comparing chunks against each other and gets 20 of its 512 tokens
spent on a string that is the same for all of them.

| stage | limit | what it is given | fits? |
|---|---|---|---|
| chunking (`path_a_chunks`) | - | sets 380 words / ~569 tokens | the source of every row below |
| bge-large embedding (documents) | **512** (`max_seq_length`) | whole chunk, ~569 tokens | **no - 72% truncated**, silently |
| bge query embedding | 512 | prefix + question, ~30 tokens | yes |
| gemini-embedding-001 (documents) | 2,048 | whole chunk, ~569 tokens | yes |
| gemini query embedding | 2,048 | question, ~20 tokens | yes |
| **bge-reranker-base** | **512** (`model_max_length`) | query **+** chunk, ~590 tokens | **no - truncated, and it is the ranker** |
| synthesis prompt | Qwen 32k / Gemini 1M | `TOP_K`=6 x `PASSAGE_CHARS`=3,700 cap, ~3.9k tokens | yes, comfortably |
| synthesis output | `MAX_NEW_TOKENS = 700` | the answer | yes |

So the two models that decide **what gets retrieved and in what order** are the only two
that cannot see a whole chunk, and the generous limits are all downstream where it does not
matter. `PASSAGE_CHARS = 3,700` never binds: the longest chunk is 3,627 characters.

**It is not theoretical.** Running all four arms on 33 labelled questions:

| embedder | reranker | recall@1 | recall@3 | recall@6 | mrr |
|---|---|---|---|---|---|
| bge | off | 21.2% | 60.6% | 66.7% | 0.408 |
| bge | on | 36.4% | 63.6% | 75.8% | 0.511 |
| gemini | off | **48.5%** | **78.8%** | **87.9%** | **0.636** |
| gemini | on | 36.4% | 66.7% | 78.8% | 0.516 |

The reranker **levels** them. With it on, the two embedders land within 0.005 MRR of each
other and their missed sets differ by one question - the cross-encoder overwrites whatever
ordering it was handed and substitutes its own, so the result stops depending on the
embedder. That lifts bge, whose own embeddings are truncated at the same 512, and drags
gemini down, whose embeddings saw the whole chunk. A reranker's ceiling is its own quality,
and this one is reading a truncated passage.

**This did not surface earlier because no reranker arm had ever been run**, not because the
sample was small. Every run before 2026-11-17 was reranker-off, on 9, 10 or 33 questions.
The bge truncation has been present in every embedding since the store was built and is
still unmeasured on its own - the bge-off row above is the only evidence, and it cannot
separate "truncated input" from "weaker model".

**Fixes, cheapest first.** The first two need no re-embedding:

1. Strip the 20-token header before reranking. Free, and it is waste in that budget.
2. Rerank a window rather than the whole chunk - the middle, or score halves and take the
   max - so the tail is not invisible.
3. Use a long-context reranker (`bge-reranker-v2-m3`, 8k). Bigger and slower, but it would
   see the passage.
4. Re-chunk to ~300 words so everything fits in 512. The real fix and the expensive one: it
   moves every chunk boundary, which invalidates both embeddings and every gold span.

Until one of them lands, **the reranker should be off**. The best configuration measured is
gemini embeddings with no reranker, and pinning the reranker on for the LLM arms - which was
the plan - would hand every one of them a worse passage set.

### O-32 - The evidence was retrieved and the model still would not connect it

*"Why did Amazon's net income change in 2022?"* The answer:

> Based on the provided evidence, the passages do not mention or explain Amazon's net
> income for 2022, nor do they discuss why it changed.

Retrieval had already found the answer. `000101872423000004_mda_0016` came back **second of
six**, and it is the MD&A's `Other Income (Expense), Net` paragraph:

> Other income (expense), net was $14.6 billion and $(16.8) billion during 2021 and 2022.
> ... Included in other income (expense), net in 2021 and 2022 is a marketable equity
> securities valuation gain (loss) of $11.8 billion and $(12.7) billion from our equity
> investment in Rivian.

The same chunk carries the $(3.2) billion tax benefit. Net income went from $33.4B to
$(2.7)B; operating income fell $12.6B and other income swung $31.4B against them. Everything
needed is on the page, in the passage that was handed to the model.

It abstained because **no sentence contains the phrase "net income"**. The paragraph is
titled for the line item it describes, not for the subtotal it feeds, and the model would
not take the one step - operating income minus other expense minus tax is net income -
that turns the retrieved text into the answer. This is not a retrieval failure. Ranked
second of six, retrieval did its job.

**Where this does and does not apply.** The Rivian loss sits **below** the operating income
line, so it does not reduce operating income, and the system is right not to say it does.
Asked *"Why did Amazon's operating income change in 2022?"* the same pipeline answered well
- North America flipping to an operating loss on fulfillment, shipping, technology and
content costs, AWS up on cost-structure productivity, all correctly cited - and never
mentioned Rivian. Operating income fell for operating reasons; net income fell mostly for
this one. The gap to close is the income-statement chain, not the attribution of Rivian to
the wrong line.

**It is doing what it was told.** `SYNTH_SYSTEM` says *"using ONLY the evidence provided.
You never use outside knowledge"*, and the prompt says *"If it does not answer the question,
say so plainly"*. Under a literal reading of "the evidence", a paragraph that never names
the subtotal does not answer a question about the subtotal. The routing made it worse: the
question went `qualitative`, so `quant()` never ran and the numbers block was empty - the
model did not even have net income as a figure to reconcile against.

**This pulls against O-27, and that is the point.** There the model was punished for doing
arithmetic it was told not to do and getting it wrong. Here it is penalised for refusing to
reason at all. The two are the same dial. What belongs in the prompt is not "compute more"
but the structural fact that the statements have a known shape - revenue less cost of
revenue is gross profit, operating income less other income (expense) and tax is net income
- so a passage about a component is evidence about the subtotal it rolls into, and may be
cited as such without recomputing any figure. That is a statement about what counts as
relevant evidence, not a licence to improvise numbers, and it leaves O-27's prohibition on
arithmetic intact.

Not fixed. Two directions, independent: route a question naming a metric through `quant()`
even when it reads as prose (same fix O-29 wants), so the subtotal is at least present as a
figure; and give synthesis the income-statement relations so a component paragraph is
admissible evidence for the line it feeds.

### O-33 - Implementation point: a metric relation map, and subheading-aware retrieval

The design for O-32, agreed but not built. Recorded now so it can be picked up cold.

**The map.** Extend the `metrics` table - which already carries `statement` and prose
relations in `description` ("Revenue minus cost of revenue", "cash_from_ops - capex") - with
each metric's components and the heading patterns that name them in a filing. The router's
metric then dissolves into its parts deterministically, with no model involvement:

    net_income        <- operating_income, other_income_expense, income_tax_expense
    operating_income  <- gross_profit, rnd_expense, sga
    gross_profit      <- revenue, cost_of_revenue

**One level, and ranked by magnitude.** Expanded transitively, `net_income` reaches every
line on the statement and re-selects the whole MD&A. Expand one level, then let the numbers
choose which components to chase: the bridge computation says which one actually moved -
AMZN 2022 was other income $-31.4B against operating income $-12.6B and tax $+8.0B - so
retrieval targets the heading for the largest contributor. The narrative targeting is driven
by the arithmetic, which keeps it deterministic and keeps `top_k` from being flooded.

**Retrieval: reserved slots, not a distance boost.** Of `k=6`, four slots go to cosine order
as today and up to two are reserved for chunks whose `subheading` matches a component
pattern, each filled by the best cosine among the matches; an unfilled reserved slot falls
back to cosine, so the count never drops.

A distance boost was considered and rejected on measured grounds. In the AMZN net income run
all 21 candidates span **0.077** of cosine distance, ranks 1-6 span 0.032, and adjacent ranks
differ by 0.000-0.006 (ranks 10, 11 and 12 are all 0.298). So a boost below ~0.005 is inside
the noise and one above ~0.077 overrides the ranking entirely; the usable window is narrow
enough that the constant decides the behaviour and nothing but tuning can choose it. Worse,
the band is embedder-specific, so a weight fitted on `gemini-embedding-001` is wrong on bge -
which would corrupt the 8-run comparison. Reserved slots introduce no constant, cap the
damage at two of six, behave identically on both embedders, and are a guarantee rather than a
nudge. If the hard partition proves too blunt the refinement is reciprocal rank fusion over
the dense and heading orderings - scale-free and graded - not a distance boost.

**What the code already gives us.** `order` is the single place ranking is decided and `kept`
the single place truncation happens (`qa_pipeline.py:925`), and `candidates` already records
per-candidate why it survived - so a reserved-slot keep can state "heading matched", and the
trace explains itself. Note `subheading` is in the Chroma metadata but is **not** copied into
the `hit` dict, so synthesis never sees the heading a passage sat under; that is a two-line
fix worth making regardless.

**Two facts that shape the work.** Chroma metadata filters do not substring-match, so the
pattern test runs in Python over a widened `RETRIEVE_K`, not in the `where` clause. And the
heading vocabulary is far smaller than `EXTENSION_TAGS` was: across all ten companies one
metric family needs about six patterns - `Other Income (Expense), Net`, `Other income, net`,
`Non-Operating Income and Expenses`, `Income Taxes`, `Income Tax Provision (Benefit)`,
`Effective tax rate`. Headings converge where XBRL tags diverge. 23% of MD&A subheadings
contain a digit (a table row captured as a heading, e.g. `Effective tax rate 13.9 % 16.4 %`);
match on a substring pattern rather than demanding a clean heading and those still land in
the right neighbourhood.

**Prerequisite.** `other_income_expense` and `income_tax_expense` are not among the 24
metrics, so the net income bridge cannot be computed today - it would leave a ~$31B residual
with nothing to attribute it to. Both are standard tags (`NonoperatingIncomeExpense`,
`IncomeTaxExpenseBenefit`): an ingestion addition, not a modelling problem.

**Scope.** This does not close O-32 on its own. There the Rivian chunk was already second of
six and the model refused it anyway; reserved slots fix the different failure where a
component passage falls below the cut. Both come out of the same map, which is the argument
for building the map first.

**It is measurable without the LLM.** For every (metric, filing) pair, does a
component-heading chunk appear in the top `k`? A pure retrieval number, and unlike the 30/30
provenance result of I-33 it is not circular.


### D-54 - `year_basis`: the fiscal/calendar choice is a parameter, not model arithmetic

The router prompt used to say *"Years are CALENDAR years. A fiscal year mentioned in the
question maps to the calendar year holding most of it."* Mapping was the only instruction -
nothing carried the basis forward, because `start_year` / `end_year` were the only year
fields and both `quant()` and `retrieve()` filtered on `calendar_year` alone. So the
conversion happened inside the model, invisibly, and a question asking for "fiscal 2024"
depended on the router silently subtracting one before anything checkable happened. That is
the one piece of arithmetic the pipeline still left to the LLM (against D-36).

Both stores already carry both columns - `financial_facts`, `v_ratios` and the chunk
metadata all have `calendar_year` and `fiscal_year` - so the basis becomes a column choice:

- router returns `year_basis` ("calendar" | "fiscal"), validated against `YEAR_BASES`
- `quant()` picks `ycol`, used in the BETWEEN, the ORDER BY, and every printed span
- `retrieve()` picks `ykey` for the Chroma metadata filter
- the prompt now says *do not convert them yourself* - the fiscal years the question names
  go through unchanged

Verified: "NVDA revenue, fiscal 2024" and "NVDA revenue, calendar 2023" both return
$60,922,000,000 - the same row reached through different columns.

**Calendar stays the default, and fiscal is single-company only.** A fiscal year is a label
each company sets for itself: "fiscal 2023" is calendar 2023 for AMD and calendar 2022 for
NVIDIA. Only MSFT, NVDA and ORCL are offset (by +1); the other seven have fiscal equal to
calendar. A cross-company fiscal query would compare periods that do not line up while
looking entirely ordinary, so `route()` forces the basis back to calendar unless exactly one
ticker is named, and traces that it did. D-13 is unchanged - calendar remains the comparison
axis; fiscal is an explicitly-requested override.

**The fiscal window ends a year later than the calendar one.** `FISCAL_WINDOW` is
(2016, 2026), because MSFT, NVDA and ORCL each have a fiscal 2026 covering calendar 2025.
The old prompt advertised 2016-2025 for every purpose, so "Microsoft's revenue in fiscal
2026" would have been declined as out of range despite being present. `FISCAL_WINDOW` and
`OFFSET_TICKERS` are both read from `filings` at import, so adding a company cannot leave
the prompt stale, and the I-41 route guard now bounds years by whichever window the basis
selects.

**Backward compatible on purpose.** Both paths read `params.get("year_basis")`, not
`params[...]`, so `evaluate.py`'s `gold_filter()` - which builds a fixed filter from the
sheet and has no such key - keeps working and defaults to calendar. Scoring basis accuracy
would need an `expected_year_basis` column in the workbook and a `year_basis_exact` field in
`evaluate.py`; neither is added yet.


### D-55 - A RAGAS question set for comparison only, built on the chunks we already have

`notebooks/ragas_testset_colab.ipynb` generates a synthetic question set with RAGAS and
writes it to `ragas_question_set.xlsx`. It is a **comparison artefact, not an evaluation**:
nothing is scored against it, no pipeline is run on it, and it does not enter
`eval/evaluation_set.xlsx`. The point is to look at RAGAS questions beside the hand-written
ones and judge by eye whether a generator produces anything our own 150 do not - a sanity
check on the workbook's coverage, not a second ground truth. D-13 and Step 13 stand.

The workbook has three sheets: `ragas_questions`, mapped onto the same 19 columns as the
eval sheets so the two can sit side by side; `ragas_raw`, the generator's own output
untouched; and `run_info`, the configuration and model names of the run that produced them.
Scope is AMZN and MSFT, fiscal 2022-24, `mda` and `risk_factors` - 312 candidate chunks in
`data/chunks.csv`, of which 40 are sampled, seed 20261130.

**It reads `data/chunks.csv`, and that is the whole reason for the notebook's shape.** RAGAS
normally splits documents itself: `default_transforms` builds `DOCUMENT` nodes, splits them
into `CHUNK` nodes, and runs its extractors over the result. Handed nodes that are already
`CHUNK` it does nothing useful, so the transform pipeline is assembled by hand -
`SummaryExtractor`, `CustomNodeFilter`, then `EmbeddingExtractor` / `ThemesExtractor` /
`NERExtractor` in parallel, then `CosineSimilarityBuilder` and `OverlapScoreBuilder`. The
docs name a `default_transforms_for_prechunked` helper; it does not exist in ragas 0.3.6,
and `ThemesExtractor` is importable only from `ragas.testset.transforms.extractors.llm_based`,
not the package it is documented under. The docs are ahead of the release.

**Two pins that are not cosmetic.** `langchain-community>=0.4,<0.4.2`, because 0.4.2 removed
`langchain_community.chat_models.vertexai` and `ragas/llms/base.py` imports it unguarded at
module scope - ragas 0.3.6 will not import at all against 0.4.2. And the embedding model is
`models/gemini-embedding-001`, the one `path_a_embed.py` already uses, with
`task_type="SEMANTIC_SIMILARITY"`: these vectors compare chunk summaries to each other
inside the knowledge graph, so the retrieval task types are the wrong ones here.


### I-48 - A RAGAS run where every model call failed looked exactly like one that worked

A run took 14,139 seconds and ended with `KnowledgeGraph(nodes: 150, relationships: 0)`, one
warning per node about a missing summary, and no error. Every LLM and embedding call had
failed. `apply_transforms` gathers coroutine results through `process_futures`, which catches
an exception and puts it in the results list as an element; the list is then discarded. A
transform that failed on all 150 nodes and one that succeeded on all 150 return the same
thing: nothing.

The cost came from the retry policy, not the failures. `RunConfig` defaults to
`max_retries=10` with backoff to 60s per wait, so each node was attempted ten times by each
of three LLM transforms - 4,500 attempts, which is exactly the error count the API console
showed. Two details make that worse than it reads. The retry policy lives on the LLM
wrapper, so passing a `RunConfig` to `apply_transforms` is not enough; it has to be set with
`generator_llm.set_run_config(...)` or the default ten attempts stand. And
`LangchainLLMWrapper.set_run_config` narrows `exception_types` to `RateLimitError` **only for
OpenAI classes** - with a Gemini wrapper every exception is retried, a permanent 404
included. A dead configuration therefore does not fail fast; it sleeps for four hours.

I contributed to the silence. The `CosineSimilarityBuilder` was given a `filter_nodes`
predicate requiring `summary_embedding` to be present, which is defensive and wrong here:
without it the builder raises `ValueError` at plan time when a filtered node lacks the
property, which is the loud failure this run needed. The guard converted it into
`relationships: 0`.

The notebook now has a preflight cell that lists the models the key can actually call,
asserts both configured names appear in that listing, and then makes one real chat call and
one real embedding call through the same wrapper objects the pipeline uses - the run cannot
begin until each has succeeded once. The stats cell counts nodes carrying `summary`,
`summary_embedding` and `entities` and raises with the stage named if any count is zero.
`max_retries` is capped at 2 and `max_workers` at 1. The general point is D-36's: a stage
that cannot tell success from total failure is not instrumented, however long it runs.


### I-49 - The Gemini calls were 404s: `gemini-2.5-flash` is retired for new keys

The preflight cell answered it on the first run:

```
404 NOT_FOUND  This model models/gemini-2.5-flash is no longer available to new users.
Please update your code to use models/gemini-3.5-flash-lite
```

So it was never rate limiting. `generateContent` returns 404 for a key that has no history
with the model, while `ListModels` still returns the name - which is why the earlier
listing looked clean and why the assertion against that listing passed. A model being
listed and a model being callable are two different facts, and only the second one can be
established by calling it. That is the whole argument for a probe call over a capability
check.

My earlier reading of this - that `langchain-google-genai` was silently substituting a
3.x model behind the 2.5 name - was wrong. The substitution is not happening in the
client; Google is refusing the named model outright and *recommending* the replacement in
the error body. Nothing was aliased.

The fix was one line, and it was a line that should never have differed:
`GEMINI_LLM = "gemini-3.5-flash-lite"`, which is the `CAPSTONE_GEMINI_LLM` default in
`qa_pipeline.py` and what every other file in the repo names. The notebook was the only place
carrying `gemini-2.5-flash` - a model this project does not use anywhere else. Generating
the comparison set with a different model than the pipeline runs would also have made the
comparison weaker, so the correct value was the project's existing one on both counts.
Same class of error as the `text-embedding-004` slip in the same notebook: a model name
invented for a new file instead of taken from the repo.


### I-50 - Persona generation has its own pre-chunked blind spot, in a third place

With the model name fixed the graph built, and `generate()` died immediately:

```
ValueError: No nodes that satisfied the given filer. Try changing the filter.
```

`generate_personas_from_kg` takes a `filter_fn` defaulting to `default_filter`, which is

```python
node.type.name == "DOCUMENT" and node.properties.get("summary_embedding") is not None
```

Every node in this graph is a `CHUNK`, because the chunks come from `data/chunks.csv`
rather than from RAGAS splitting a document. So the filter matched nothing. This is the
same assumption as D-55's transform problem and in fact the third place it surfaces -
`default_transforms`, then `CosineSimilarityBuilder`, now persona generation. The library
treats "pre-chunked input" as a supported mode in its documentation, but the default of
every stage is written for the case where RAGAS did the splitting itself. Expect it
wherever a stage has a node filter.

**Fixed by supplying personas instead of deriving them.** `TestsetGenerator.persona_list`
is a constructor field, and `generate()` calls `generate_personas_from_kg` only when it is
`None`; passing a list skips the call. Three fixed readers are defined in `PERSONAS` -
equity research analyst, risk and compliance officer, long-term retail investor - chosen
to match the kinds of question the workbook already contains. A persona shapes the wording
of a question rather than its subject, so fixing them costs nothing in coverage, removes
three LLM calls, and makes successive runs comparable with each other.

**Two sharp edges in how the list is consumed.** `generate()` does
`random.shuffle(self.persona_list)` **in place** and then slices `[:num_personas]`, where
`num_personas` defaults to 3. A list longer than that silently drops members, and which
ones depends on the global RNG - so a run is not reproducible even with every other seed
fixed. The notebook calls `random.seed(SEED)` immediately before `generate()` and passes
`num_personas=len(personas)`.

The `try/except TypeError` fallback around `generate()` is also gone. It was there in case
the signature lacked `run_config`; v0.3.6 accepts it, and a bare `except TypeError` around
a call that does the entire generation would have swallowed a genuine argument error and
silently re-run the whole thing with different arguments. Same failure mode as I-48 -
an exception handler that turns a loud error into a confusing one.


### I-51 - `OverlapScoreBuilder` and `MultiHopSpecificQuerySynthesizer` disagree about a shape

Generation failed with 11 pydantic errors, one per matched entity pair:

```
11 validation errors for ThemesPersonasInput
themes.0  Input should be a valid string
          [input_value=('Microsoft Corporation', 'Microsoft Corporation'), input_type=tuple]
```

The writer, in `transforms/relationship_builders/traditional.py`, stores the matched
entities as 2-tuples:

```python
if verdict:
    overlapped_items.append((x, y))
```

The reader, in `synthesizers/multi_hop/specific.py`, passes that list through unchanged
unless it is a dict:

```python
themes = (list(overlapped_items.keys())
          if isinstance(overlapped_items, dict) else overlapped_items)
prompt_input = ThemesPersonasInput(themes=themes, personas=persona_list)
```

and `ThemesPersonasInput.themes` is declared `t.List[str]`. So v0.3.6 cannot run its own
multi-hop-specific synthesizer on edges its own overlap builder produced. Two details make
it worse than a plain type error. The guard directly above tests
`isinstance(item, (str, Iterable))`, and a tuple is `Iterable`, so the one check meant to
catch this passes it through. And the very next statement is

```python
combinations = [[item] if isinstance(item, str) else list(item) for item in themes]
```

which only makes sense for non-string items - the same function handles tuples in one line
and forbids them in the line before. Unlike D-55's three pre-chunking assumptions this is
not about our input shape: nothing we feed it changes the outcome.

**Fixed in the graph, not in the library.** A cell before `kg.save()` rewrites
`overlapped_items` on every overlap edge as a de-duplicated list of strings, keeping both
members of each pair, and then asserts that no non-string survives. Both members because
the pair is (entity from node A, entity from node B) matched at JARO_WINKLER >= 0.9, so
they are near-spellings of one concept - `("Microsoft", "Microsoft Cloud")` - and either
is a usable anchor. Each string then becomes its own single-element combination, so a node
matches when its own `entities` contain it, which is what a bridge concept means.

The dict branch would also have worked - a `{x: y}` mapping yields string keys - and it is
clearly the shape the author had in mind. A flat list was chosen because the mapping
direction carries no meaning here and `{x: y}` would silently drop every pair sharing an
`x`, which on single-issuer filings is most of them.


### I-52 - Scaling the graph: enrichment partitions, edges do not

The 40-chunk run of D-55 covers two tickers and three years because entity overlap needs a
narrow corpus to produce anything (a wide sample gives almost no cross-filing bridges and
`default_query_distribution` then drops the multi-hop-specific synthesizer). The obvious
way to widen it is to build a graph per ticker pair - AMZN+MSFT, AMZN+NVDA, and so on -
and combine. Combining the **graphs** does not work, and the reason is worth keeping.

Enrichment is per-node. A summary, themes, entities and an embedding depend only on that
chunk's text, so a node enriched alone is identical to the same node enriched beside 6,000
others. Relationships are not: both builders sweep all pairs **within the graph they are
handed**. Concatenate the `nodes` and `relationships` of a per-ticker graph A and B and the
result has zero A-B edges - not few, zero - so every cross-company bridge is missing and
the widened run yields a narrower question space than the 40-chunk one. The correct
decomposition is by stage, not by subset: enrich once over the union and persist
(`kg.save()` already does this), then build edges over the whole node set.

**Pairwise runs are fine for edge building, with two conditions.** Enrich every selected
chunk once and assemble each pair's graph from cached nodes, or MSFT's chunks are
summarised in all nine pairs containing MSFT for identical output. And keep only edges
whose endpoints differ in ticker, running intra-company graphs once per ticker, or every
within-MSFT bridge reappears nine times and single-company questions swamp the set. With
both, 10 tickers is 10 intra-runs plus 45 cross-runs and the partitioning is a complete,
non-redundant cover of the pair space.

**The cost is linear in money and quadratic in CPU, which is the opposite of the
assumption.** Edge building makes no model calls at all: cosine is a matrix product and
overlap is string distance. But `OverlapScoreBuilder` is a pure-Python nested loop over
every node pair times every entity pair. At the full 6,986 chunks with ~20 entities each
that is ~24M node pairs x ~400 comparisons, order 10 billion Jaro-Winkler calls driven from
Python - hours of CPU, with no knob in the library. Enrichment, meanwhile, is ~4 LLM calls
per node, so ~28,000 calls for the full corpus, which at `MAX_WORKERS = 1` on a free-tier
key is not a plan.

**Blocking fixes the cost and the bridge quality together, and they are one problem.** Build
an inverted index `entity -> {node_ids}`, drop entities whose document frequency exceeds a
ceiling, and compare only pairs co-occurring in a surviving posting list. The comparison set
collapses, and the surviving edges are the selective ones - the frequency ceiling *is* the
IDF cut that D-55's `OVERLAP_MIN` only approximates. Note which direction the problem scales
in: more chunks per issuer makes the company-name bridge more common in absolute terms, so a
threshold tuned at 312 chunks does not transfer to 6,986. Match density is scale-invariant,
which sounds reassuring and means the junk-edge count grows with the corpus.

**The company name is a high-value bridge across tickers and worthless within one.** This is
the non-obvious part. An AMZN chunk naming Microsoft is a competitive-landscape passage;
paired with an MSFT chunk about Azure it supports a question that genuinely needs both
filings. Inside MSFT's own filing the same string is in nearly every chunk and selects
nothing. So a hand-written stoplist of issuer names - the obvious cleanup, and what the
`('Microsoft', 'Microsoft')` pairs in the I-51 traceback invite - would delete the best
cross-company edges. Frequency relative to the pool, not the identity of the token, is what
separates signal from noise, and IDF gets that right where a stoplist cannot. Restricting
each pair-run to cross-ticker edges also removes the self-referential overlap for free.

**Not actually the direction to go, though.** Production eval sets are mostly mined from
real queries and grown by incident, with synthetic generation as a cold-start device and a
regression smoke test; golden sets stay in the hundreds because the binding constraint is
verification, not generation. 45 pair-runs at 40 questions each is 1,800 questions nobody
can hand-check, so questions-per-pair should be set backwards from the labelling budget -
two or three - at which point the generation volume is irrelevant. O-34 is the better use of
the same effort.


### O-34 - The quantitative half can be templated from `financial_facts`, not generated

Entity overlap is a discovery mechanism: it is how you find that two passages are related
when you do not know what is in your corpus. We are not in that position for anything
numeric. `financial_facts`, `v_ratios`, `filings`, the 24 metrics and the fiscal calendar
already assert which company reported which figure for which period, so a comparison
question can be emitted from the structure top-down rather than discovered from text:

> Which grew faster between FY2022 and FY2024, {A}'s {metric} or {B}'s?

filled from the tables. The answer is **computed, not model-written**, so it is verified by
construction - the one thing D-55 says the RAGAS set cannot supply. And it populates exactly
the six columns that came out blank in the RAGAS mapping: `expected_route`,
`expected_metric`, `expected_computation`, `expected_value`, `test`, `pack`.

**This bears on O-18.** The 73 pre-filled `expected_value` rows in the workbook already are
this pattern, done by hand. If a meaningful share of O-18's 110 unlabelled questions are
metric comparisons, templating turns a labelling problem into a code problem for that
subset. Not all of them - a question whose answer is a quote from Item 1A has no table
behind it and stays hand-made. D-43 already counted this: of O-18's 110, only 51 need a
`gold_quote`, and the split there is the right starting point for deciding which rows a
template can reach.

**Scope, and what it does not claim.** Templated questions are only as varied as the
templates, so they test the quant path thoroughly and the router's robustness to phrasing
barely at all - the opposite failure from the synthetic set, which varies phrasing and
targets nothing. The two are complementary and neither replaces hand-written questions for
the qualitative half. Nothing is built yet; this records where the next effort is better
spent than on I-52's 45 pair-runs.


### D-56 - The marking rubric, written down before the second arm is marked

A second arm (Claude) gets the same 125 questions and the same hand marking, so the two
can be compared. The marks are the measuring instrument for everything downstream -
including the judge's own accuracy - and they were made weeks apart by one person against
a rule that existed only in that person's head. Written down after the fact the rule would
be a rationalisation of the Gemini marks; written down before the Claude marks it is a
rule. So it goes here first, derived from what the Gemini marks actually did rather than
from what a rubric ought to say.

**The three points.** `1` the answer is usable as it stands. `0.5` the answer is on the
right company, period and filing, and what it does say is true, but the execution is
incomplete. `0` the answer is not usable: the claim is unsupported, irrelevant, or wrong.

**What `0.5` meant on the Gemini arm, by case.** All eight are one of three failures:

- *the router returned one metric where the question needed two* (B16, B8). The metric it
  did return was correct, so the half-answer is genuinely half. A ratio question answered
  with the numerator is not a wrong answer, it is an unfinished one.
- *the rows were right and the aggregation never happened* (B7, B18). "Average net margin
  across all ten companies" came back as ten individual margins. Every figure in the reply
  is correct; the one thing the question asked for is missing.
- *the passage only partly supports the claim* (L4, L11, L18). Right filing, right section,
  and the retrieved text carries part of the answer or a near neighbour of it - L18's
  question asks for AWS operating margin and the MD&A states only operating income.

**What separated `0` from `0.5` where both were "bad retrieval".** L4 and L11 scored `0.5`
on bad retrieval; L25, H14 and H30 scored `0` on the same note. Degree is the distinction
and it has to be stated or the rule is not reproducible: retrieval that still yields a
true, partly-responsive statement is `0.5`; retrieval that yields a statement the corpus
does not support, or that answers a different question, is `0`. The note records the cause,
the mark records the usefulness, and they are not the same axis.

**`0` also covers two cases that are not retrieval failures at all.** H57 is a hallucination
through a guard that did not fire - an answer invented for a year outside the corpus, which
is worse than silence and cannot be half-credited. X6 through X10 are the five structural
questions - basis changes, restatements, non-comparable gross margins - and the system
scored `0` on every one. That uniformity makes them the highest-signal rows in the set: any
mark above `0` from the second arm is the single most interesting result available, and a
second sweep of five `0`s is itself a finding about what retrieval over filings cannot do.

**`Hallucination` is a separate axis, not a score.** C4 is `0.5` with the flag set: the
answer is a real figure for fiscal 2026 asked of calendar 2026, so it is half-right and
fabricated-in-framing at once. Collapsing the two columns would lose that. The flag counts
assertions the corpus does not support; the score counts usefulness to the asker.

**`Type` is the third axis and the judge is asked for it too.** The existing values are
Correct, Wrong/Half/Not Given, No Computation, Wrong Year, Hallucination, and Structural.
Asking the judge to emit the same taxonomy costs nothing on top of the verdict and yields
agreement on the *category* of failure as well as its severity - a judge that scores a row
`0` for the wrong reason is only visible if both are recorded.

**Known limits of this rubric, so they are not discovered later.** It was derived from 17
contested rows out of 125, which is a thin base for a general rule. The marks on the two
arms are by the same person, so nothing here measures inter-rater agreement, and the
intra-rater check (a blind re-mark of the contested Gemini rows) is the ceiling on any
judge's achievable agreement rather than a validation of the rubric itself. And recognition
is not controlled: the re-marked rows are the ones most likely to be remembered.

### D-57 - Peer groups are membership, not a label

`companies.peer_group` held one group per company, set by hand in `load_sql.py`:
semiconductors (AMD, AVGO, MU, NVDA), software_platforms (GOOGL, META, MSFT, PLTR),
cloud_infrastructure (AMZN, ORCL). Nothing read it. That was survivable while nothing
read it, and wrong the moment the router did.

**One label per company does not describe these companies.** Microsoft sells Azure and
Office; Amazon sells AWS and parcels; Oracle sells databases and cloud. Forced to pick
one, the old dict put MSFT and GOOGL in software only - so `cloud_infrastructure` meant
AMZN and ORCL, and "the average gross margin of the cloud companies" would have been
computed over two companies with no Azure and no GCP in it, while reading as though it
covered the field. A wrong answer that states its own scope is recoverable; this one
would not have stated it.

**A membership table, not a code word.** The alternative considered was a composite code
in the existing column - `S` semiconductors, `SP` software, `CSP` both - which collides
on its own terms: the `S` in `CSP` is software and the bare `S` is semiconductors, so
"who is in cloud?" becomes a `LIKE '%C%'` and the prompt needs a decoder. One row per
(ticker, peer_group) answers membership in both directions with a `WHERE`, and
`GROUP BY peer_group` builds the prompt line directly.

    CREATE TABLE company_peer_groups (ticker, peer_group, primary_group)

`primary_group` marks the one row whose label `companies.peer_group` repeats, so the
old column and its `NOT NULL` survive and anything reading it keeps working. Validation
asserts exactly one primary per company.

**The memberships, and the two that are arguable.** semiconductors = AMD, AVGO, MU,
NVDA. cloud_infrastructure = AMZN, GOOGL, MSFT, ORCL. software_platforms = AMZN, GOOGL,
META, MSFT, ORCL, PLTR. AMZN is in software_platforms because it is an e-commerce
platform, which also means a "cloud" comparison that includes it is dominated by a
company whose revenue is mostly retail - the group names the business line, not the
revenue mix, and no group here is weighted. AVGO is deliberately NOT in
software_platforms: its software revenue only exists from FY2024 (VMware), membership
here carries no year dimension, and putting it in would make AVGO a software peer for
2016 as well.

**Segments are not peer groups, and this does not add them.** `financial_facts` has no
segment dimension - every row is company-level. So "how do the cloud companies' margins
compare" is answerable and "how much of Microsoft's revenue is Azure" is not, by any
grouping of the companies.

**Not done here: a cross-company mean.** `computation: "average"` averages one ticker
across years. Asked for "the cloud average" the pipeline now returns all four members'
real figures with their citations, which is what stops the model inventing them, but the
averaging across companies is still left to the model. A `peer_average` computation is
the obvious next step and is deliberately not in this change.

**Rollout.** `scripts/migrate_peer_groups.py` adds the table to an existing
`capstone.db` rather than rebuilding: a rebuild re-reads every filing and re-uploads
150 MB to Drive to add fourteen rows. It parses `GROUPS` out of `load_sql.py` with
`ast` instead of importing it, because importing that module runs the whole build - so
the study design still has exactly one definition. `qa_pipeline.py` falls back to the
single-label column if the table is absent, so an older database still runs.

### D-58 - The router returns a list of metrics

The router returned one metric. Its own prompt asked for `"metric": [metrics mentioned
from the lists] or null` - a list - while `route()` read it as a string, so a model that
obeyed the schema had its answer coerced to nothing and a model that disobeyed it got
one metric by luck. Two questions failed on exactly this: "Palantir revenue against its
inventory" and the revenue-versus-inventory comparison.

**One query per metric, joined above.** `quant()` is now a wrapper over `quant_one()`.
Each metric has its own unit, its own fact-or-view branch, and its own restatement and
split handling; merging them into one statement would put all of that at risk to save a
round trip. The wrapper renumbers the `N#` keys into one key space across the metrics,
concatenates the rows with a `metric` column, and labels each block in the computed
summary. Capped at four metrics.

**`metric` survives as the first of them.** `evaluate.py` scores one `expected_metric`
per row; comparing a list against a string would score every quantitative row wrong. So
`params["metric"]` stays, and `params["metrics"]` is what the quantitative path loops
over. Single-metric params with no `metrics` key still work unchanged, which is the
path `gold_filter()` builds.

**A missing metric is reported, not dropped.** PLTR and META report no inventory in any
year. Previously those companies simply did not appear in the result, so an answer
listing three of four companies carried nothing to say the fourth was absent rather than
zero. `quant_one()` now flags every asked-for ticker that returned no rows: "the filings
report no inventory for PLTR, META over 2023-2023 - the figure is absent, not zero".
This is the same principle as the peer-group expansion in D-57: the model is told what
is not there, instead of being left to fill the gap.

### I-53 - The Claude arm cannot be pinned to temperature 0

The first Claude run died ten seconds in:

    TypeError: Messages.create() got an unexpected keyword argument 'temperature'

Not a version problem. Claude Haiku 5.5 does not accept `temperature`, `top_p` or
`top_k` at all - the migration guide says to omit all three and prompt instead - and the
SDK rejects the argument before any request leaves the machine. Removing it unblocks the
run, and that is where the interesting part starts.

**`temperature=0` was load-bearing, and the arm now runs without it.** D-36 rests on
greedy decoding: the router emits JSON that has to parse, the evaluation has to be
reproducible, and the reply cache is only legitimate because the same prompt would have
produced the same reply anyway. The local Qwen arm is greedy (`do_sample=False`) and the
Gemini arm sets `temperature=0`. The Claude arm can set neither. Its determinism now
rests on the cache alone - the first reply for a prompt is whatever the model said that
once, and every later read of that key returns it. That is reproducibility of a RUN, not
of the MODEL, and the distinction belongs in the write-up rather than in a footnote: a
re-run from an empty cache may not reproduce these answers.

**Thinking is disabled rather than left adaptive.** Haiku 5.5 reasons by default. Three
reasons not to let it: thinking counts toward `max_tokens`, which is 700 here, so a reply
could stop before emitting any text; neither Flash-Lite nor Qwen3-4B reasons before
answering, so leaving it on would vary the vendor and the reasoning mode together; and the
whole arm exists to vary one thing. Worth revisiting as its own arm later - "does thinking
help on filings?" is a real question - but not inside this comparison.

**A refusal is now a marker, not an empty string.** This model can decline with
`stop_reason: "refusal"` and no text, and has no server-side fallback. An empty answer
reaching the evaluation would be hand-marked 0 with nothing to say why, so the refusal
returns `[model declined to answer this request]` and is deliberately not cached.

**Still open: the output budget may not be comparable, by an unknown amount.** Haiku 5.5
uses the 4.7-era tokenizer, which Anthropic documents as producing about 30 percent more
tokens for the same text. That figure is against EARLIER CLAUDE MODELS, not against Gemini
- the two vendors' tokenizers have no published ratio, so the direction of the problem is
known and its size is not. `MAX_NEW_TOKENS` is 700 for every arm, and 700 tokens is a
different amount of prose on each. Answer length is not what the rubric scores, but a
truncated answer is marked `0.5` or `0` on completeness, so a budget difference could
surface as a quality difference. Measure it before adjusting anything: count the same
answer's tokens under both tokenizers rather than assuming 30 percent carries across
vendors.
