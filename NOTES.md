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
| `v_growth` | company x metric x year | YoY abs + %, joined on `calendar_year - 1` (a gap gives no row); `same_concept = 0` flags a tag change |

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

### D-38 - Synthesis sees the WHOLE retrieved chunk, not a trimmed head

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
B1-B8 and C1-C9 are ported verbatim from `validation_questions_quant.md`; the rest are
drafted in the same style, each carrying a `test` column naming the failure it targets.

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
