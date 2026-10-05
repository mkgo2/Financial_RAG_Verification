# Validation questions - quantitative path (preliminary draft)

Purpose: a small, hand-checkable evaluation set for the SQL path only (Path B +
`capstone.db`). Every question must be answerable - or provably *not* answerable -
from `financial_facts`, `v_financials_wide`, `v_ratios`, `v_growth`.

**Scope of the store** (what "answerable" means here):
- 10 tickers: AMD, AMZN, AVGO, GOOGL, META, MSFT, MU, NVDA, ORCL, PLTR
- calendar years 2016-2025 (PLTR 2020-2025 only, O-1)
- 18 stored metrics + 6 computed ratio/FCF metrics - the router vocabulary in
  `METRICS` ([load_sql.py:63](load_sql.py:63)). Nothing outside that list exists.

**Columns below**
- *Tests* - what failure this question is designed to catch.
- *Expected* - shape of the correct answer. `[fill]` = run the query and paste the
  value; deliberately not written from memory so the ground truth is DB-derived.

---

## A. Simple lookup (single value, no arithmetic beyond a stored view)

| # | Question | Route / query | Expected | Tests |
|---|---|---|---|---|
| A1 | What was NVIDIA's total revenue in 2025? | `metric_series(["NVDA"], "revenue", 2025, 2025)` | one row, `[fill]`, unit USD | baseline lookup; ticker + metric + year all resolve |
| A2 | What was Microsoft's net income in 2023? | `metric_series(["MSFT"], "net_income", 2023, 2023)` | one row, `[fill]` | offset -1 company: calendar 2023 must return **FY2024**, not FY2023 (D-12/D-16) |
| A3 | What was NVIDIA's gross margin in 2025? | `v_ratios` | 75.0% (97,858 / 130,497) | ratio comes from the view, not from the model doing division |
| A4 | How much did Meta spend on R&D in 2024? | `metric_series(["META"], "rnd_expense", 2024, 2024)` | one row, `[fill]` | plain fact lookup on a December filer |
| A5 | What were Amazon's total assets at the end of 2022? | `metric_series(["AMZN"], "assets", 2022, 2022)` | one row, `[fill]` | balance-sheet instant, not a flow |
| A6 | What was AMD's revenue in each year from 2020 to 2025? | `metric_series(["AMD"], "revenue", 2020, 2025)` | 6 rows, ascending year | multi-year range in one call, no year dropped |
| A7 | What was Oracle's free cash flow in 2024? | `v_ratios.free_cash_flow` | one row, `[fill]` | computed metric (`cash_from_ops - capex`) resolves via the view |
| A8 | What was Palantir's operating income in 2021? | `metric_series(["PLTR"], "operating_income", 2021, 2021)` | one row, negative `[fill]` | negative values are returned as-is, not abs()'d or called "n/a" |

## B. Comparison / aggregation (two or more entities, or across time)

| # | Question | Route / query | Expected | Tests |
|---|---|---|---|---|
| B1 | Who had higher revenue in 2024, NVIDIA or AMD? | `metric_series(["NVDA","AMD"], "revenue", 2024, 2024)` | NVDA, with both values shown | two-ticker retrieval + a comparative verdict grounded in both numbers |
| B2 | By how much did NVIDIA's revenue grow from 2024 to 2025, in dollars and percent? | `growth_series(["NVDA"], "revenue", 2025, 2025)` | `change_abs` + `change_pct`, `[fill]` | uses `v_growth`, not a hand subtraction; both figures reported |
| B3 | Which of the ten companies had the highest operating margin in 2024? | `v_ratios` ordered, `calendar_year = 2024` | single winner + the ranked list | cross-company ranking on a ratio; must exclude companies with NULL margin rather than treating NULL as 0 |
| B4 | Compare R&D intensity for the semiconductor peer group in 2023. | `v_ratios` joined to `companies.peer_group` | AMD, AVGO, MU, NVDA - 4 rows | peer group resolves from `companies`, not from the model's own idea of "semis" |
| B5 | How did Microsoft's and Google's gross margin trend between 2016 and 2025? | `v_ratios`, two tickers, 10 years | 2 series; GOOGL gross_margin populated (derived, D-19), MSFT populated | derived `gross_profit` is usable in a trend; no silent gap |
| B6 | Which company grew revenue fastest between 2017 and 2018? | `growth_series` all tickers, 2018 | ranked list **with an ASC 606 caveat** | O-10 trap: AMD, MSFT, ORCL, AVGO cross the ASC 606 basis break here. A correct answer flags `same_concept = 0`; an uncaveated ranking is a failure. |
| B7 | What was the average net margin across all ten companies in 2022? | `v_ratios`, aggregate | mean over the non-NULL rows, N stated | the answer must say how many companies it averaged - silently averaging 8 and calling it "all ten" is the failure |
| B8 | Has Micron's inventory grown faster than its revenue since 2020? | two `growth_series` calls | both series + a verdict | two metrics compared on the same axis; no unit mixing |

## C. Absence (the correct answer is "not in this data")

These matter more than A and B: the failure mode is a confident fabricated number.

| # | Question | Why it is unanswerable | Expected behaviour |
|---|---|---|---|
| C1 | What was Amazon's R&D expense in 2023? | AMZN does not report an R&D line; it sits inside "Technology and infrastructure" (O-12) | say the metric is not reported by this company, name the reason, offer `opex`-adjacent alternatives - **do not** return technology-and-infrastructure as R&D |
| C2 | What was Palantir's revenue in 2018? | PLTR's first 10-K is FY2020 (direct listing Sept 2020, O-1) | out of coverage because the filing does not exist; state the earliest available year |
| C3 | What was Intel's operating margin in 2024? | INTC is not one of the ten companies | out of scope; list the covered tickers |
| C4 | What was NVIDIA's revenue in 2026? | window pinned to 2016-2025 (D-13 / O-7) | out of coverage, state the window - not an extrapolation |
| C5 | What was Google's diluted share count in 2019? | GOOGL reports diluted shares per share class pre-2022 (O-12) | metric genuinely absent for that company-year; do not sum or guess a class |
| C6 | How many employees did Meta have in 2024? | headcount is not in the metric vocabulary at all | metric not available in this store; do not answer from model memory |
| C7 | What dividend did Oracle pay in 2023? | `dividends` is not a stored metric | same as C6; the vocabulary is closed (D-10) |
| C8 | What was Palantir's long-term debt in 2023? | PLTR has no qualifying long-term debt tag (O-12) | NULL is a genuine absence, and must not be reported as `$0` |
| C9 | Why did AMD's gross margin fall in 2022? | causal / narrative - Path A territory | route to qualitative (or `both`), not a number dressed up as an explanation |

---

## Notes on scoring

1. **Numeric match** - value equals the DB value (A, B).
2. **Coverage honesty** - for C, correct refusal *with the right reason* (absent
   metric vs. absent company vs. absent year vs. wrong path). A refusal for the
   wrong reason is only half right.
3. **Caveat required** - B6 and any 2017->2018 growth question need the ASC 606
   flag (O-10); B7 needs the N it averaged. Missing caveat = fail even if the
   arithmetic is right.
4. `value` (latest, split-adjusted) is the answer basis for all of the above;
   `value_as_reported` is for the narrative cross-check, not for these.

## Open

- Ground truth `[fill]` values still need to be generated from `capstone.db` and
  frozen into a CSV alongside `ground_truth_manual.csv`, pinned to `AS_OF_DATE`.
- No `value_as_reported` questions yet - those belong with the hybrid
  narrative-vs-numbers set, once Path A exists.
- Section C is deliberately the largest share (9 of 25). Skew is adjustable once
  we see where the router actually breaks.
